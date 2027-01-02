from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional, List, Dict, Any

from sqlalchemy import func
from sqlmodel import select

from txwtf.core.bank import Bank
from txwtf.core.model import (
    ExchangeLog,
    LimitOrder,
    BankAccount,
    User,
    Group,
    GroupAssociation,
    GroupPermission,
    Candlestick,
)
from txwtf.core.errors import MarketError, PermissionError
from txwtf.core.codes import ErrorCode, PermissionCode
from txwtf.core import authorize_database_session, _is_user_group_admin_of
from txwtf.core.events import emit_market_event, EventType
from txwtf.core.notification import (
    notify_order_submitted,
    notify_order_cancelled,
    notify_order_filled,
    notify_order_complete,
)

# The fee the market API charges (get_market_router), and the DSL's market verbs
# (txwtf.dsl) with it. TODO: make it a setting.
MARKET_FEE = Decimal("0.001")

# Supported candlestick intervals in minutes
CANDLESTICK_INTERVALS = {
    "1m": 1,
    "5m": 5,
    "15m": 15,
    "30m": 30,
    "1h": 60,
    "4h": 240,
    "1d": 1440,
    "1w": 10080,
}


# Escrow system user configuration
ESCROW_SYSTEM_USERNAME = "__escrow__"
ESCROW_SYSTEM_EMAIL = "escrow@system.internal"
ESCROW_SYSTEM_NAME = "Escrow System"
ESCROW_GROUP_NAME = "__escrow_group__"

# Cache for escrow user ID to avoid repeated lookups
_escrow_user_id_cache: Optional[int] = None


async def _get_or_create_escrow_user(session) -> int:
    """
    Get or create the dedicated escrow system user for internal market operations.
    This user has permission to transfer between any accounts (BankAccountTransfer).

    Returns the user ID of the escrow system user.
    """
    global _escrow_user_id_cache

    # Check cache first
    if _escrow_user_id_cache is not None:
        # Verify the cached user still exists AND is the escrow user
        # (The ID check alone isn't sufficient because a fresh in-memory
        # database might have a different user with the same ID)
        user = await session.get(User, _escrow_user_id_cache)
        if user is not None and user.username == ESCROW_SYSTEM_USERNAME:
            return _escrow_user_id_cache
        _escrow_user_id_cache = None

    # Check if escrow user already exists
    stmt = select(User).where(User.username == ESCROW_SYSTEM_USERNAME)
    result = await session.exec(stmt)
    user = result.first()

    if user is not None:
        _escrow_user_id_cache = user.id
        return user.id

    # Create escrow system user
    # Use a random password since this user should never log in
    import secrets

    random_password = secrets.token_urlsafe(64)

    escrow_user = User(
        username=ESCROW_SYSTEM_USERNAME,
        email=ESCROW_SYSTEM_EMAIL,
        password=random_password,  # Hashing not needed - user can't login
        name=ESCROW_SYSTEM_NAME,
    )
    session.add(escrow_user)
    await session.commit()
    await session.refresh(escrow_user)

    # Create escrow group with transfer permissions
    escrow_group = Group(
        name=ESCROW_GROUP_NAME,
        desc="System group for escrow operations",
        creator_user_id=escrow_user.id,
    )
    session.add(escrow_group)
    await session.commit()
    await session.refresh(escrow_group)

    # Add escrow user to the group
    membership = GroupAssociation(
        user_id=escrow_user.id,
        group_id=escrow_group.id,
        is_group_admin=False,
    )
    session.add(membership)

    # Grant necessary permissions to the escrow group
    # These permissions allow the escrow system to perform internal market operations:
    # - BankAccountTransfer: Transfer between any accounts (for escrow operations)
    # - BankAccountsCreate: Create system accounts like __market__
    # - BankAccountBalance: Check balances during operations
    escrow_permissions = [
        PermissionCode.BankAccountTransfer,
        PermissionCode.BankAccountsCreate,
        PermissionCode.BankAccountBalance,
    ]
    for perm_code in escrow_permissions:
        permission = GroupPermission(
            group_id=escrow_group.id,
            permission_code=int(perm_code),
        )
        session.add(permission)

    await session.commit()

    _escrow_user_id_cache = escrow_user.id
    return escrow_user.id


@asynccontextmanager
async def escrow_context(session):
    """
    Context manager that temporarily elevates session to escrow system user
    for internal market operations (order matching, escrow transfers).

    This is used when the matching engine needs to transfer between escrow
    accounts that may belong to different users. Rather than bypassing
    authorization, we elevate to a dedicated escrow system user who has
    proper permissions for cross-user transfers.
    """
    original_user_id = None
    had_user_id = hasattr(session, "__user_id")

    if had_user_id:
        original_user_id = getattr(session, "__user_id")

    # Get or create the escrow system user
    escrow_user_id = await _get_or_create_escrow_user(session)

    # Elevate to escrow system user
    session.__user_id = escrow_user_id

    try:
        yield
    finally:
        # Restore original user context
        if had_user_id:
            session.__user_id = original_user_id
        elif hasattr(session, "__user_id"):
            delattr(session, "__user_id")


class Market:
    def __init__(self, bank: Bank, fee: Decimal):
        self.bank = bank
        self.fee = fee
        # Backfill timestamp: when set, exchange logs use this timestamp instead of now()
        # This is ONLY for simulation/testing data generation, never for production trades
        self._backfill_timestamp: Optional[datetime] = None

    def set_backfill_timestamp(self, timestamp: Optional[datetime]) -> None:
        """
        Set a timestamp to use for exchange log entries instead of the current time.

        This is ONLY intended for simulation/testing to generate historical data
        for candlestick charts. In production, this should never be called.

        Args:
            timestamp: The datetime to use for exchange logs, or None to use current time.

        WARNING: Using this in production would create incorrect audit trails.
        """
        self._backfill_timestamp = timestamp

    def clear_backfill_timestamp(self) -> None:
        """Clear the backfill timestamp, returning to normal real-time logging."""
        self._backfill_timestamp = None

    async def get_order_book(
        self, base_symbol: str, quote_symbol: str, limit: int = 50
    ) -> Dict[str, Any]:
        """
        Get the order book for a trading pair.
        Returns bids (buying base with quote) and asks (selling base for quote).

        Permission: MarketOrderBookGet
        """
        await authorize_database_session(
            self.bank._session, PermissionCode.MarketOrderBookGet
        )

        base_id = await self.bank._get_currency_id_by_symbol(base_symbol)
        quote_id = await self.bank._get_currency_id_by_symbol(quote_symbol)

        # Get all active orders for the pair
        stmt = select(LimitOrder).where(
            LimitOrder.cancelled == False,
            LimitOrder.fill_amount < LimitOrder.exchange_amount,
            (
                (LimitOrder.currency_id == base_id)
                & (LimitOrder.exchange_currency_id == quote_id)
            )
            | (
                (LimitOrder.currency_id == quote_id)
                & (LimitOrder.exchange_currency_id == base_id)
            ),
        )
        res = await self.bank._session.exec(stmt)
        orders = res.all()

        bids = []
        asks = []

        for o in orders:
            remaining = o.exchange_amount - o.fill_amount
            if remaining <= 0:
                continue

            if o.currency_id == quote_id and o.exchange_currency_id == base_id:
                # Bid: user gives quote to get base, price = amount (quote) / exchange_amount (base)
                price = o.amount / o.exchange_amount
                base_remaining = remaining
                quote_amount = base_remaining * price
                bids.append(
                    {
                        "id": o.id,
                        "price": str(price),
                        "amount": str(base_remaining),  # Amount in base currency
                        "total": str(quote_amount),  # Total in quote currency
                        "account_id": o.account_id,
                        "timestamp": (
                            o.create_timestamp.isoformat()
                            if o.create_timestamp
                            else None
                        ),
                    }
                )
            elif o.currency_id == base_id and o.exchange_currency_id == quote_id:
                # Ask: user gives base to get quote, price = exchange_amount (quote) / amount (base)
                price = o.exchange_amount / o.amount
                # Remaining is in quote currency, convert to base
                base_remaining = remaining * (o.amount / o.exchange_amount)
                quote_amount = remaining
                asks.append(
                    {
                        "id": o.id,
                        "price": str(price),
                        "amount": str(base_remaining),  # Amount in base currency
                        "total": str(quote_amount),  # Total in quote currency
                        "account_id": o.account_id,
                        "timestamp": (
                            o.create_timestamp.isoformat()
                            if o.create_timestamp
                            else None
                        ),
                    }
                )

        # Sort bids descending by price (highest first)
        bids.sort(key=lambda x: Decimal(x["price"]), reverse=True)
        # Sort asks ascending by price (lowest first)
        asks.sort(key=lambda x: Decimal(x["price"]))

        return {
            "base": base_symbol,
            "quote": quote_symbol,
            "bids": bids[:limit],
            "asks": asks[:limit],
        }

    async def get_order_book_binned(
        self, base_symbol: str, quote_symbol: str, num_bins: int = 20
    ) -> Dict[str, Any]:
        """
        Get a binned (histogram) view of the order book for a trading pair.

        This aggregates orders into price bins to show liquidity distribution.
        Useful for visualizing market depth when there are many orders.

        Args:
            base_symbol: The base currency symbol (e.g., 'BTC')
            quote_symbol: The quote currency symbol (e.g., 'USD')
            num_bins: Number of bins for the histogram (default 20, max is number of orders)

        Returns:
            Dict with:
                - base: base currency symbol
                - quote: quote currency symbol
                - bid_bins: list of {price_min, price_max, price_mid, total_amount, total_value, order_count}
                - ask_bins: list of {price_min, price_max, price_mid, total_amount, total_value, order_count}
                - spread: difference between lowest ask and highest bid
                - mid_price: midpoint between best bid and best ask

        Permission: MarketOrderBookGet
        """
        await authorize_database_session(
            self.bank._session, PermissionCode.MarketOrderBookGet
        )

        base_id = await self.bank._get_currency_id_by_symbol(base_symbol)
        quote_id = await self.bank._get_currency_id_by_symbol(quote_symbol)

        # Get all active orders for the pair (no limit - we need all for binning)
        stmt = select(LimitOrder).where(
            LimitOrder.cancelled == False,
            LimitOrder.fill_amount < LimitOrder.exchange_amount,
            (
                (LimitOrder.currency_id == base_id)
                & (LimitOrder.exchange_currency_id == quote_id)
            )
            | (
                (LimitOrder.currency_id == quote_id)
                & (LimitOrder.exchange_currency_id == base_id)
            ),
        )
        res = await self.bank._session.exec(stmt)
        orders = res.all()

        bids = []
        asks = []

        for o in orders:
            remaining = o.exchange_amount - o.fill_amount
            if remaining <= 0:
                continue

            if o.currency_id == quote_id and o.exchange_currency_id == base_id:
                # Bid: user gives quote to get base
                price = o.amount / o.exchange_amount
                base_remaining = remaining
                quote_amount = base_remaining * price
                bids.append(
                    {
                        "price": price,
                        "amount": base_remaining,
                        "total": quote_amount,
                    }
                )
            elif o.currency_id == base_id and o.exchange_currency_id == quote_id:
                # Ask: user gives base to get quote
                price = o.exchange_amount / o.amount
                base_remaining = remaining * (o.amount / o.exchange_amount)
                quote_amount = remaining
                asks.append(
                    {
                        "price": price,
                        "amount": base_remaining,
                        "total": quote_amount,
                    }
                )

        def bin_orders(
            orders_list: List[Dict], num_bins: int, ascending: bool = True
        ) -> List[Dict[str, Any]]:
            """Bin a list of orders into price histogram buckets."""
            if not orders_list:
                return []

            prices = [o["price"] for o in orders_list]
            min_price = min(prices)
            max_price = max(prices)

            # Limit bins to number of unique prices or requested bins
            unique_prices = len(set(prices))
            actual_bins = min(num_bins, unique_prices, len(orders_list))

            if actual_bins <= 0:
                return []

            if min_price == max_price:
                # All orders at same price - single bin
                total_amount = sum(o["amount"] for o in orders_list)
                total_value = sum(o["total"] for o in orders_list)
                return [
                    {
                        "price_min": str(min_price),
                        "price_max": str(max_price),
                        "price_mid": str(min_price),
                        "total_amount": str(total_amount),
                        "total_value": str(total_value),
                        "order_count": len(orders_list),
                    }
                ]

            # Calculate bin width
            bin_width = (max_price - min_price) / actual_bins

            bins = []
            for i in range(actual_bins):
                bin_min = min_price + (bin_width * i)
                bin_max = min_price + (bin_width * (i + 1))

                # For last bin, include max_price
                if i == actual_bins - 1:
                    bin_orders_in_range = [
                        o for o in orders_list if bin_min <= o["price"] <= bin_max
                    ]
                else:
                    bin_orders_in_range = [
                        o for o in orders_list if bin_min <= o["price"] < bin_max
                    ]

                if bin_orders_in_range:
                    total_amount = sum(o["amount"] for o in bin_orders_in_range)
                    total_value = sum(o["total"] for o in bin_orders_in_range)
                    bins.append(
                        {
                            "price_min": str(bin_min),
                            "price_max": str(bin_max),
                            "price_mid": str((bin_min + bin_max) / 2),
                            "total_amount": str(total_amount),
                            "total_value": str(total_value),
                            "order_count": len(bin_orders_in_range),
                        }
                    )

            # Sort bins by price
            bins.sort(key=lambda x: Decimal(x["price_mid"]), reverse=not ascending)
            return bins

        # Bin bids (descending - highest price first)
        bid_bins = bin_orders(bids, num_bins, ascending=False)
        # Bin asks (ascending - lowest price first)
        ask_bins = bin_orders(asks, num_bins, ascending=True)

        # Calculate spread and mid price
        best_bid = max((b["price"] for b in bids), default=None) if bids else None
        best_ask = min((a["price"] for a in asks), default=None) if asks else None

        spread = None
        mid_price = None
        if best_bid is not None and best_ask is not None:
            spread = str(best_ask - best_bid)
            mid_price = str((best_bid + best_ask) / 2)

        return {
            "base": base_symbol,
            "quote": quote_symbol,
            "bid_bins": bid_bins,
            "ask_bins": ask_bins,
            "num_bids": len(bids),
            "num_asks": len(asks),
            "best_bid": str(best_bid) if best_bid else None,
            "best_ask": str(best_ask) if best_ask else None,
            "spread": spread,
            "mid_price": mid_price,
        }

    async def get_exchange_logs(
        self, base_symbol: str, quote_symbol: str, limit: int = 100, offset: int = 0
    ) -> List[Dict[str, Any]]:
        """
        Get exchange logs (trade history) for a trading pair.

        Args:
            base_symbol: The base currency symbol
            quote_symbol: The quote currency symbol
            limit: Maximum number of logs to return
            offset: Number of logs to skip (for pagination)

        Permission logic:
        - MarketExchangeLogGetAsUser: View logs involving current user's accounts
        - MarketExchangeLogGetAsGroup: View logs for users in groups where current user is admin
        - MarketExchangeLogGet: View all logs (admin)
        """
        session_user_id = getattr(self.bank._session, "__user_id", None)

        # Check permissions
        can_view_all = False
        can_view_group = False
        can_view_self = False

        try:
            await authorize_database_session(
                self.bank._session, PermissionCode.MarketExchangeLogGet
            )
            can_view_all = True
        except PermissionError:
            pass

        if not can_view_all:
            try:
                await authorize_database_session(
                    self.bank._session, PermissionCode.MarketExchangeLogGetAsGroup
                )
                can_view_group = True
            except PermissionError:
                pass

        if not can_view_all and not can_view_group:
            try:
                await authorize_database_session(
                    self.bank._session, PermissionCode.MarketExchangeLogGetAsUser
                )
                can_view_self = True
            except PermissionError:
                pass

        if not can_view_all and not can_view_group and not can_view_self:
            raise PermissionError(
                ErrorCode.AccessDenied, "No permission to view exchange logs"
            )

        base_id = await self.bank._get_currency_id_by_symbol(base_symbol)
        quote_id = await self.bank._get_currency_id_by_symbol(quote_symbol)

        stmt = (
            select(ExchangeLog)
            .where(
                (
                    (ExchangeLog.from_currency_id == base_id)
                    & (ExchangeLog.to_currency_id == quote_id)
                )
                | (
                    (ExchangeLog.from_currency_id == quote_id)
                    & (ExchangeLog.to_currency_id == base_id)
                )
            )
            .order_by(ExchangeLog.timestamp.desc())
            .offset(offset)
            .limit(limit)
        )

        res = await self.bank._session.exec(stmt)
        logs = res.all()

        # Get user's accounts if filtering is needed
        user_account_ids = set()
        group_user_ids = set()

        if not can_view_all:
            # Get current user's accounts
            user_accounts_stmt = select(BankAccount.id).where(
                BankAccount.user_id == session_user_id
            )
            user_accounts_res = await self.bank._session.exec(user_accounts_stmt)
            user_account_ids = set(user_accounts_res.all())

            if can_view_group:
                # Get all users in groups where current user is admin
                all_accounts_stmt = select(BankAccount.id, BankAccount.user_id)
                all_accounts_res = await self.bank._session.exec(all_accounts_stmt)
                for acc_id, user_id in all_accounts_res.all():
                    if user_id == session_user_id:
                        user_account_ids.add(acc_id)
                    elif await _is_user_group_admin_of(
                        self.bank._session, session_user_id, user_id
                    ):
                        user_account_ids.add(acc_id)

        result = []
        for log in logs:
            # Filter based on permissions
            if not can_view_all:
                if (
                    log.from_account_id not in user_account_ids
                    and log.to_account_id not in user_account_ids
                ):
                    continue  # Skip logs that don't involve user's accounts

            # Normalize to base/quote format
            # Price should be in quote/base units (how much quote per 1 base)
            if log.from_currency_id == base_id:
                # Sold base for quote
                # exchange_rate = from_amount/to_amount = base/quote
                # We need quote/base, so invert
                price = (
                    Decimal("1") / log.exchange_rate
                    if log.exchange_rate
                    else Decimal("0")
                )
                amount = log.from_amount
                total = log.to_amount
                side = "sell"
            else:
                # Bought base with quote
                # exchange_rate = from_amount/to_amount = quote/base (already correct!)
                price = log.exchange_rate
                amount = log.to_amount
                total = log.from_amount
                side = "buy"

            result.append(
                {
                    "id": log.id,
                    "price": str(price),
                    "amount": str(amount),
                    "total": str(total),
                    "side": side,
                    "from_account_id": log.from_account_id,
                    "to_account_id": log.to_account_id,
                    "timestamp": log.timestamp.isoformat() if log.timestamp else None,
                }
            )

        return result

    async def get_24h_volume(
        self, base_symbol: str, quote_symbol: str
    ) -> Dict[str, Any]:
        """
        Get 24-hour trading volume for a trading pair.

        Permission: MarketExchangeLogGetAsUser

        Returns:
            {
                "base_volume": str,  # Total base currency traded
                "quote_volume": str,  # Total quote currency traded
                "trade_count": int,  # Number of trades
                "high": str,  # Highest price
                "low": str,  # Lowest price
            }
        """
        await authorize_database_session(
            self.bank._session, PermissionCode.MarketExchangeLogGetAsUser
        )

        base_id = await self.bank._get_currency_id_by_symbol(base_symbol)
        quote_id = await self.bank._get_currency_id_by_symbol(quote_symbol)

        # Get timestamp for 24 hours ago
        from datetime import datetime, timedelta, timezone

        cutoff = datetime.now(timezone.utc) - timedelta(hours=24)

        stmt = select(ExchangeLog).where(
            (
                (
                    (ExchangeLog.from_currency_id == base_id)
                    & (ExchangeLog.to_currency_id == quote_id)
                )
                | (
                    (ExchangeLog.from_currency_id == quote_id)
                    & (ExchangeLog.to_currency_id == base_id)
                )
            )
            & (ExchangeLog.timestamp >= cutoff)
        )

        res = await self.bank._session.exec(stmt)
        logs = res.all()

        base_volume = Decimal("0")
        quote_volume = Decimal("0")
        prices = []

        for log in logs:
            if log.from_currency_id == base_id:
                # Sold base for quote
                base_volume += log.from_amount
                quote_volume += log.to_amount
                price = (
                    Decimal("1") / log.exchange_rate
                    if log.exchange_rate
                    else Decimal("0")
                )
            else:
                # Bought base with quote
                base_volume += log.to_amount
                quote_volume += log.from_amount
                price = log.exchange_rate
            if price > 0:
                prices.append(price)

        return {
            "base_volume": str(base_volume),
            "quote_volume": str(quote_volume),
            "trade_count": len(logs),
            "high": str(max(prices)) if prices else "0",
            "low": str(min(prices)) if prices else "0",
        }

    async def get_price_change(
        self, base_symbol: str, quote_symbol: str, hours: int = 24
    ) -> Dict[str, Any]:
        """
        Get price change percentage over a configurable time period.

        Args:
            base_symbol: The base currency symbol
            quote_symbol: The quote currency symbol
            hours: Number of hours to look back (default 24)

        Permission: MarketExchangeLogGetAsUser

        Returns:
            {
                "current_price": str,      # Most recent trade price
                "open_price": str,         # Price at start of period (oldest trade in period)
                "high": str,               # Highest price in period
                "low": str,                # Lowest price in period
                "change_percent": str,     # Percentage change
                "hours": int               # Time period used
            }
        """
        await authorize_database_session(
            self.bank._session, PermissionCode.MarketExchangeLogGetAsUser
        )

        base_id = await self.bank._get_currency_id_by_symbol(base_symbol)
        quote_id = await self.bank._get_currency_id_by_symbol(quote_symbol)

        from datetime import datetime, timedelta, timezone

        cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)

        # Get trades within the time period, ordered by timestamp
        stmt = (
            select(ExchangeLog)
            .where(
                (
                    (
                        (ExchangeLog.from_currency_id == base_id)
                        & (ExchangeLog.to_currency_id == quote_id)
                    )
                    | (
                        (ExchangeLog.from_currency_id == quote_id)
                        & (ExchangeLog.to_currency_id == base_id)
                    )
                )
                & (ExchangeLog.timestamp >= cutoff)
            )
            .order_by(ExchangeLog.timestamp.asc())
        )

        res = await self.bank._session.exec(stmt)
        logs = res.all()

        if not logs:
            # No trades in period, try to get the last trade before the period
            last_trade_stmt = (
                select(ExchangeLog)
                .where(
                    (
                        (ExchangeLog.from_currency_id == base_id)
                        & (ExchangeLog.to_currency_id == quote_id)
                    )
                    | (
                        (ExchangeLog.from_currency_id == quote_id)
                        & (ExchangeLog.to_currency_id == base_id)
                    )
                )
                .order_by(ExchangeLog.timestamp.desc())
                .limit(1)
            )
            res = await self.bank._session.exec(last_trade_stmt)
            last_log = res.first()

            if last_log:
                if last_log.from_currency_id == base_id:
                    price = (
                        Decimal("1") / last_log.exchange_rate
                        if last_log.exchange_rate
                        else Decimal("0")
                    )
                else:
                    price = last_log.exchange_rate
                return {
                    "current_price": str(price),
                    "open_price": str(price),
                    "high": str(price),
                    "low": str(price),
                    "change_percent": "0",
                    "hours": hours,
                }
            return {
                "current_price": "0",
                "open_price": "0",
                "high": "0",
                "low": "0",
                "change_percent": "0",
                "hours": hours,
            }

        prices = []
        for log in logs:
            if log.from_currency_id == base_id:
                price = (
                    Decimal("1") / log.exchange_rate
                    if log.exchange_rate
                    else Decimal("0")
                )
            else:
                price = log.exchange_rate
            if price > 0:
                prices.append(price)

        if not prices:
            return {
                "current_price": "0",
                "open_price": "0",
                "high": "0",
                "low": "0",
                "change_percent": "0",
                "hours": hours,
            }

        open_price = prices[0]  # First trade in period
        current_price = prices[-1]  # Last trade in period

        if open_price > 0:
            change_percent = ((current_price - open_price) / open_price) * 100
        else:
            change_percent = Decimal("0")

        return {
            "current_price": str(current_price),
            "open_price": str(open_price),
            "high": str(max(prices)),
            "low": str(min(prices)),
            "change_percent": str(change_percent),
            "hours": hours,
        }

    async def get_all_exchange_logs(
        self, limit: int = 100, offset: int = 0
    ) -> Dict[str, Any]:
        """
        Get exchange logs (trade history) for ALL trading pairs.

        Args:
            limit: Maximum number of logs to return
            offset: Number of logs to skip (for pagination)

        Permission logic:
        - MarketExchangeLogGet: View all logs (admin) - required for this endpoint

        Returns:
            {
                "entries": List of trade entries,
                "total_count": Total number of trades,
                "limit": The limit used,
                "offset": The offset used
            }
        """
        from sqlalchemy import func

        # This endpoint requires admin-level permission to view all exchange logs
        await authorize_database_session(
            self.bank._session, PermissionCode.MarketExchangeLogGet
        )

        # Get total count
        count_stmt = select(func.count()).select_from(ExchangeLog)
        total_count = await self.bank._session.scalar(count_stmt) or 0

        # Get paginated data
        stmt = (
            select(ExchangeLog)
            .order_by(ExchangeLog.timestamp.desc())
            .offset(offset)
            .limit(limit)
        )
        res = await self.bank._session.exec(stmt)
        logs = res.all()

        # Build a cache of currency symbols
        currency_cache = {}

        async def get_currency_symbol(currency_id: int) -> str:
            if currency_id not in currency_cache:
                currency_cache[currency_id] = await self.bank.currency_symbol(
                    currency_id
                )
            return currency_cache[currency_id]

        result = []
        for log in logs:
            from_symbol = await get_currency_symbol(log.from_currency_id)
            to_symbol = await get_currency_symbol(log.to_currency_id)

            result.append(
                {
                    "id": log.id,
                    "from_currency": from_symbol,
                    "to_currency": to_symbol,
                    "from_amount": str(log.from_amount),
                    "to_amount": str(log.to_amount),
                    "from_fee": str(log.from_fee),
                    "to_fee": str(log.to_fee),
                    "exchange_rate": str(log.exchange_rate),
                    "from_account_id": log.from_account_id,
                    "to_account_id": log.to_account_id,
                    "timestamp": log.timestamp.isoformat() if log.timestamp else None,
                }
            )

        return {
            "entries": result,
            "total_count": total_count,
            "limit": limit,
            "offset": offset,
        }

    def _get_candle_start_time(self, dt: datetime, interval_minutes: int) -> datetime:
        """
        Get the start time of the candle that contains the given datetime.
        """
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        # Truncate to start of candle period
        epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
        total_minutes = int((dt - epoch).total_seconds() / 60)
        candle_start_minutes = (total_minutes // interval_minutes) * interval_minutes
        return epoch + timedelta(minutes=candle_start_minutes)

    async def _build_candles_from_logs(
        self,
        base_id: int,
        quote_id: int,
        interval_minutes: int,
        start_time: datetime,
        end_time: datetime,
    ) -> List[Dict[str, Any]]:
        """
        Build candlestick data from exchange logs for the given time range.
        This is an internal helper that processes raw trade data into candles.
        """
        # Get all trades in the time range for this pair
        stmt = (
            select(ExchangeLog)
            .where(
                (
                    (
                        (ExchangeLog.from_currency_id == base_id)
                        & (ExchangeLog.to_currency_id == quote_id)
                    )
                    | (
                        (ExchangeLog.from_currency_id == quote_id)
                        & (ExchangeLog.to_currency_id == base_id)
                    )
                )
                & (ExchangeLog.timestamp >= start_time)
                & (ExchangeLog.timestamp < end_time)
            )
            .order_by(ExchangeLog.timestamp.asc())
        )

        res = await self.bank._session.exec(stmt)
        logs = res.all()

        if not logs:
            return []

        # Group trades by candle period
        candles_dict: Dict[datetime, Dict[str, Any]] = {}

        for log in logs:
            # Calculate price: quote per base
            if log.from_currency_id == base_id:
                # Traded base -> quote, price = to_amount / from_amount
                price = (
                    log.to_amount / log.from_amount if log.from_amount else Decimal("0")
                )
                base_volume = log.from_amount
                quote_volume = log.to_amount
            else:
                # Traded quote -> base, price = from_amount / to_amount
                price = (
                    log.from_amount / log.to_amount if log.to_amount else Decimal("0")
                )
                base_volume = log.to_amount
                quote_volume = log.from_amount

            if price <= 0:
                continue

            candle_start = self._get_candle_start_time(log.timestamp, interval_minutes)

            if candle_start not in candles_dict:
                candles_dict[candle_start] = {
                    "timestamp": candle_start,
                    "open": price,
                    "high": price,
                    "low": price,
                    "close": price,
                    "volume": base_volume,
                    "quote_volume": quote_volume,
                    "trade_count": 1,
                    "last_log_id": log.id,
                }
            else:
                candle = candles_dict[candle_start]
                candle["high"] = max(candle["high"], price)
                candle["low"] = min(candle["low"], price)
                candle["close"] = price  # Most recent becomes close
                candle["volume"] += base_volume
                candle["quote_volume"] += quote_volume
                candle["trade_count"] += 1
                if log.id and (
                    candle["last_log_id"] is None or log.id > candle["last_log_id"]
                ):
                    candle["last_log_id"] = log.id

        # Sort by timestamp and return
        sorted_candles = sorted(candles_dict.values(), key=lambda x: x["timestamp"])
        return sorted_candles

    async def update_candlestick_cache(
        self, base_symbol: str, quote_symbol: str, interval: str = "1h"
    ) -> int:
        """
        Update the candlestick cache for a trading pair.
        Processes new exchange logs since the last cached candle.

        Args:
            base_symbol: The base currency symbol
            quote_symbol: The quote currency symbol
            interval: Candle interval (1m, 5m, 15m, 30m, 1h, 4h, 1d, 1w)

        Returns:
            Number of candles updated/created
        """
        if interval not in CANDLESTICK_INTERVALS:
            raise MarketError(
                ErrorCode.MarketInvalidOrder, f"Invalid interval: {interval}"
            )

        interval_minutes = CANDLESTICK_INTERVALS[interval]
        base_id = await self.bank._get_currency_id_by_symbol(base_symbol)
        quote_id = await self.bank._get_currency_id_by_symbol(quote_symbol)

        # Find the last cached candle for this pair/interval
        stmt = (
            select(Candlestick)
            .where(
                (Candlestick.base_currency_id == base_id)
                & (Candlestick.quote_currency_id == quote_id)
                & (Candlestick.interval_minutes == interval_minutes)
            )
            .order_by(Candlestick.timestamp.desc())
            .limit(1)
        )

        res = await self.bank._session.exec(stmt)
        last_candle = res.first()

        # Determine start time for processing
        if last_candle:
            # Start from the last candle's timestamp to update it + any new ones
            start_time = last_candle.timestamp
            last_log_id = last_candle.last_exchange_log_id or 0
        else:
            # Find the earliest exchange log for this pair
            first_log_stmt = (
                select(ExchangeLog)
                .where(
                    (
                        (ExchangeLog.from_currency_id == base_id)
                        & (ExchangeLog.to_currency_id == quote_id)
                    )
                    | (
                        (ExchangeLog.from_currency_id == quote_id)
                        & (ExchangeLog.to_currency_id == base_id)
                    )
                )
                .order_by(ExchangeLog.timestamp.asc())
                .limit(1)
            )
            res = await self.bank._session.exec(first_log_stmt)
            first_log = res.first()
            if not first_log:
                return 0  # No trades at all
            start_time = self._get_candle_start_time(
                first_log.timestamp, interval_minutes
            )
            last_log_id = 0

        end_time = datetime.now(timezone.utc)

        # Build candles from logs
        candle_data = await self._build_candles_from_logs(
            base_id, quote_id, interval_minutes, start_time, end_time
        )

        # Upsert candles into the cache
        updated_count = 0
        for cd in candle_data:
            # Skip if no new trades since last update
            if (
                cd["last_log_id"]
                and cd["last_log_id"] <= last_log_id
                and last_candle
                and cd["timestamp"] == last_candle.timestamp
            ):
                continue

            # Check if candle exists
            existing_stmt = select(Candlestick).where(
                (Candlestick.base_currency_id == base_id)
                & (Candlestick.quote_currency_id == quote_id)
                & (Candlestick.interval_minutes == interval_minutes)
                & (Candlestick.timestamp == cd["timestamp"])
            )
            res = await self.bank._session.exec(existing_stmt)
            existing = res.first()

            if existing:
                # Update existing candle
                existing.open_price = cd["open"]
                existing.high_price = cd["high"]
                existing.low_price = cd["low"]
                existing.close_price = cd["close"]
                existing.volume = cd["volume"]
                existing.quote_volume = cd["quote_volume"]
                existing.trade_count = cd["trade_count"]
                existing.last_exchange_log_id = cd["last_log_id"]
                self.bank._session.add(existing)
            else:
                # Create new candle
                candle = Candlestick(
                    base_currency_id=base_id,
                    quote_currency_id=quote_id,
                    interval_minutes=interval_minutes,
                    timestamp=cd["timestamp"],
                    open_price=cd["open"],
                    high_price=cd["high"],
                    low_price=cd["low"],
                    close_price=cd["close"],
                    volume=cd["volume"],
                    quote_volume=cd["quote_volume"],
                    trade_count=cd["trade_count"],
                    last_exchange_log_id=cd["last_log_id"],
                )
                self.bank._session.add(candle)
            updated_count += 1

        await self.bank._session.commit()
        return updated_count

    async def get_candlesticks(
        self,
        base_symbol: str,
        quote_symbol: str,
        interval: str = "1h",
        limit: int = 100,
        end_time: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """
        Get candlestick (OHLCV) data for a trading pair.

        Automatically updates the cache if needed, then returns cached data.

        Args:
            base_symbol: The base currency symbol (e.g., 'BTC')
            quote_symbol: The quote currency symbol (e.g., 'USD')
            interval: Candle interval (1m, 5m, 15m, 30m, 1h, 4h, 1d, 1w)
            limit: Maximum number of candles to return (most recent first)
            end_time: End time for the query (defaults to now)

        Permission: MarketExchangeLogGetAsUser

        Returns:
            {
                "candles": List of candle data,
                "interval": The interval string,
                "interval_minutes": The interval in minutes,
                "base_symbol": Base currency,
                "quote_symbol": Quote currency,
                "count": Number of candles returned
            }
        """
        await authorize_database_session(
            self.bank._session, PermissionCode.MarketExchangeLogGetAsUser
        )

        if interval not in CANDLESTICK_INTERVALS:
            raise MarketError(
                ErrorCode.MarketInvalidOrder, f"Invalid interval: {interval}"
            )

        interval_minutes = CANDLESTICK_INTERVALS[interval]
        base_id = await self.bank._get_currency_id_by_symbol(base_symbol)
        quote_id = await self.bank._get_currency_id_by_symbol(quote_symbol)

        if end_time is None:
            end_time = datetime.now(timezone.utc)
        elif end_time.tzinfo is None:
            end_time = end_time.replace(tzinfo=timezone.utc)

        # Update the cache before querying
        await self.update_candlestick_cache(base_symbol, quote_symbol, interval)

        # Query cached candles
        stmt = (
            select(Candlestick)
            .where(
                (Candlestick.base_currency_id == base_id)
                & (Candlestick.quote_currency_id == quote_id)
                & (Candlestick.interval_minutes == interval_minutes)
                & (Candlestick.timestamp <= end_time)
            )
            .order_by(Candlestick.timestamp.desc())
            .limit(limit)
        )

        res = await self.bank._session.exec(stmt)
        candles = res.all()

        # Reverse to get chronological order
        candles = list(reversed(candles))

        result = []
        for c in candles:
            result.append(
                {
                    "timestamp": c.timestamp.isoformat() if c.timestamp else None,
                    "open": str(c.open_price),
                    "high": str(c.high_price),
                    "low": str(c.low_price),
                    "close": str(c.close_price),
                    "volume": str(c.volume),
                    "quote_volume": str(c.quote_volume),
                    "trade_count": c.trade_count,
                }
            )

        return {
            "candles": result,
            "interval": interval,
            "interval_minutes": interval_minutes,
            "base_symbol": base_symbol,
            "quote_symbol": quote_symbol,
            "count": len(result),
        }

    async def get_fee(self) -> str:
        """
        Get the current market fee as a decimal string (e.g., "0.001" for 0.1%).
        """
        return str(self.fee)

    async def get_trading_pairs(
        self, quote_symbol: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """
        Get all trading pairs that have activity (orders or trades).

        Permission: MarketTradingPairsGet

        Args:
            quote_symbol: If provided, only return pairs where this symbol is the quote currency.
                         This also ensures the pair is formatted with this as the quote.
                         If None, pairs are returned with base/quote determined by currency ID order.

        Returns:
            List of trading pairs with base, quote, and pair string.
        """
        await authorize_database_session(
            self.bank._session, PermissionCode.MarketTradingPairsGet
        )

        # Get unique currency pairs from orders
        stmt = select(
            LimitOrder.currency_id, LimitOrder.exchange_currency_id
        ).distinct()
        res = await self.bank._session.exec(stmt)
        pairs_from_orders = res.all()

        # Get unique pairs from exchange logs
        stmt2 = select(
            ExchangeLog.from_currency_id, ExchangeLog.to_currency_id
        ).distinct()
        res2 = await self.bank._session.exec(stmt2)
        pairs_from_logs = res2.all()

        # Combine and deduplicate
        pair_set = set()
        for c1, c2 in pairs_from_orders:
            pair_set.add((min(c1, c2), max(c1, c2)))
        for c1, c2 in pairs_from_logs:
            pair_set.add((min(c1, c2), max(c1, c2)))

        # If quote_symbol is specified, get its ID for filtering
        quote_id = None
        if quote_symbol:
            quote_id = await self.bank._get_currency_id_by_symbol(quote_symbol)

        result = []
        for c1_id, c2_id in pair_set:
            c1_sym = await self.bank.currency_symbol(c1_id)
            c2_sym = await self.bank.currency_symbol(c2_id)

            if quote_id is not None:
                # Filter to only pairs containing the specified quote currency
                if c1_id == quote_id:
                    base_sym, quote_sym = c2_sym, c1_sym
                elif c2_id == quote_id:
                    base_sym, quote_sym = c1_sym, c2_sym
                else:
                    # This pair doesn't include the requested quote currency, skip it
                    continue
            else:
                # Default: use ID ordering (lower ID is base, higher ID is quote)
                if c1_id < c2_id:
                    base_sym, quote_sym = c1_sym, c2_sym
                else:
                    base_sym, quote_sym = c2_sym, c1_sym

            result.append(
                {
                    "base": base_sym,
                    "quote": quote_sym,
                    "pair": f"{base_sym}/{quote_sym}",
                }
            )

        return sorted(result, key=lambda x: x["pair"])

    async def list_orders(
        self, account_id: int, currency_symbol: Optional[str] = None
    ) -> List[LimitOrder]:
        """
        List orders for an account.

        Permission logic:
        - MarketOrderGetAsUser: List orders for current user's accounts
        - MarketOrderGetAsGroup: List orders for accounts owned by users in groups
          where current user is admin
        - MarketOrderGet: List orders for any account (admin)
        """
        # Get the account to check ownership
        account = await self.bank._session.get(BankAccount, account_id)
        if not account:
            raise MarketError(ErrorCode.MarketInvalidOrder, "Account not found")

        session = self.bank._session
        if hasattr(session, "__user_id"):
            current_user_id = getattr(session, "__user_id")

            if account.user_id == current_user_id:
                # Viewing own orders
                await authorize_database_session(
                    session, PermissionCode.MarketOrderGetAsUser
                )
            elif await _is_user_group_admin_of(
                session, current_user_id, account.user_id
            ):
                # Viewing orders for a user in a group where current user is admin
                await authorize_database_session(
                    session, PermissionCode.MarketOrderGetAsGroup
                )
            else:
                # Viewing arbitrary orders - requires full permission
                await authorize_database_session(session, PermissionCode.MarketOrderGet)

        stmt = select(LimitOrder).where(
            LimitOrder.account_id == account_id,
            LimitOrder.cancelled == False,
            LimitOrder.fill_amount < LimitOrder.exchange_amount,
        )
        if currency_symbol is not None:
            currency_id = await self.bank._get_currency_id_by_symbol(currency_symbol)
            stmt = stmt.where(
                (LimitOrder.currency_id == currency_id)
                | (LimitOrder.exchange_currency_id == currency_id)
            )
        stmt = stmt.order_by(LimitOrder.create_timestamp.desc())
        res = await self.bank._session.exec(stmt)
        return res.all()

    async def add_limit_order(
        self,
        account_id: int,
        currency_symbol: str,
        exchange_currency_symbol: str,
        amount: Decimal,
        exchange_amount: Decimal,
    ) -> LimitOrder:
        """
        Create a limit order.

        Permission logic:
        - MarketOrderCreateAsUser: Create orders for current user's accounts
        - MarketOrderCreateAsGroup: Create orders for accounts owned by users in groups
          where current user is admin (not used yet)
        - MarketOrderCreate: Create orders for any account (admin)
        """
        if amount <= 0 or exchange_amount <= 0:
            raise MarketError(ErrorCode.MarketIllegalValue, "Amounts must be positive")
        if currency_symbol == exchange_currency_symbol:
            raise MarketError(
                ErrorCode.MarketInvalidCurrency, "Currencies must be different"
            )

        # Get the account to check ownership
        account = await self.bank._session.get(BankAccount, account_id)
        if not account:
            raise MarketError(ErrorCode.MarketInvalidOrder, "Account not found")

        session = self.bank._session
        if hasattr(session, "__user_id"):
            current_user_id = getattr(session, "__user_id")

            if account.user_id == current_user_id:
                # Creating order for own account
                await authorize_database_session(
                    session, PermissionCode.MarketOrderCreateAsUser
                )
            elif await _is_user_group_admin_of(
                session, current_user_id, account.user_id
            ):
                # Creating order for a user in a group where current user is admin
                await authorize_database_session(
                    session, PermissionCode.MarketOrderCreateAsGroup
                )
            else:
                # Creating order for arbitrary account - requires full permission
                await authorize_database_session(
                    session, PermissionCode.MarketOrderCreate
                )

        price = amount / exchange_amount

        currency_id = await self.bank._get_currency_id_by_symbol(currency_symbol)
        exchange_currency_id = await self.bank._get_currency_id_by_symbol(
            exchange_currency_symbol
        )
        acc_name = await self.bank.get_name(account_id)
        escrow_name = f"escrow_{acc_name}"
        escrow_id = await self.bank.account(escrow_name)
        # Transfer the amount of currency_symbol from account_id to escrow_id
        await self.bank.transfer(account_id, escrow_id, amount, currency_symbol)
        # Create the order
        order = LimitOrder(
            account_id=account_id,
            escrow_account_id=escrow_id,
            currency_id=currency_id,
            exchange_currency_id=exchange_currency_id,
            amount=amount,
            exchange_amount=exchange_amount,
            price=price,
            fill_amount=Decimal("0"),
            cancelled=False,
        )
        self.bank._session.add(order)
        await self.bank._session.commit()
        # After commit, get the order ID from SQLAlchemy's identity map
        # Use inspect() to avoid triggering lazy loading on expired object
        from sqlalchemy import inspect

        order_id = inspect(order).identity[0] if inspect(order).identity else None
        if order_id is None:
            # Identity not available, must refresh to get ID
            await self.bank._session.refresh(order)
            order_id = order.id
        else:
            # We have the ID, try to refresh but handle failure gracefully
            try:
                await self.bank._session.refresh(order)
            except Exception:
                # Refresh failed, but we already have the ID from inspect()
                # The object will be re-fetched after _resolve_order_book anyway
                pass
        # Resolve the order book
        await self._resolve_order_book(currency_symbol, exchange_currency_symbol)
        # Re-fetch order by ID since _resolve_order_book commits and may expire the object
        # Note: order may be None if it was fully matched and deleted during resolution
        order = await self.bank._session.get(LimitOrder, order_id)

        # Emit market order created event
        session_user_id = getattr(self.bank._session, "__user_id", None)
        await emit_market_event(
            EventType.MARKET_ORDER_PLACED,
            user_id=session_user_id,
            data={
                "order_id": order_id,  # Use saved order_id in case order was fully matched
                "account_id": account_id,
                "currency": currency_symbol,
                "exchange_currency": exchange_currency_symbol,
                "base_currency": currency_symbol,
                "quote_currency": exchange_currency_symbol,
                "amount": str(amount),
                "exchange_amount": str(exchange_amount),
                "price": str(price),
            },
        )

        # Create notification for order submitted
        account = await self.bank._session.get(BankAccount, account_id)
        if account and account.user_id and session_user_id:
            await notify_order_submitted(
                session=self.bank._session,
                user_id=account.user_id,
                order_id=order_id,  # Use saved order_id
                order_type="limit",
                amount=str(amount),
                currency=currency_symbol,
                exchange_currency=exchange_currency_symbol,
                price=str(price),
            )

        return order

    async def cancel_limit_order(self, order_id: int):
        """
        Cancel a limit order.

        Permission logic:
        - MarketOrderCancelAsUser: Cancel orders for current user's accounts
        - MarketOrderCancelAsGroup: Cancel orders for accounts owned by users in groups
          where current user is admin
        - MarketOrderCancel: Cancel any order (admin)
        """
        order = await self.bank._session.get(LimitOrder, order_id)
        if order is None:
            raise MarketError(ErrorCode.MarketInvalidOrder, "Order not found")
        if order.cancelled:
            raise MarketError(ErrorCode.MarketOrderCancelled, "Order already cancelled")

        # Get the account to check ownership
        account = await self.bank._session.get(BankAccount, order.account_id)
        if not account:
            raise MarketError(ErrorCode.MarketInvalidOrder, "Account not found")

        session = self.bank._session
        if hasattr(session, "__user_id"):
            current_user_id = getattr(session, "__user_id")

            if account.user_id == current_user_id:
                # Cancelling own order
                await authorize_database_session(
                    session, PermissionCode.MarketOrderCancelAsUser
                )
            elif await _is_user_group_admin_of(
                session, current_user_id, account.user_id
            ):
                # Cancelling order for a user in a group where current user is admin
                await authorize_database_session(
                    session, PermissionCode.MarketOrderCancelAsGroup
                )
            else:
                # Cancelling arbitrary order - requires full permission
                await authorize_database_session(
                    session, PermissionCode.MarketOrderCancel
                )

        order.cancelled = True
        self.bank._session.add(order)
        await self.bank._session.commit()
        # Transfer remaining give back from escrow using escrow system user
        remaining_give = order.amount - order.amount * (
            order.fill_amount / order.exchange_amount
        )
        if remaining_give > 0:
            currency_symbol = await self.bank.currency_symbol(order.currency_id)
            async with escrow_context(self.bank._session):
                await self.bank.transfer(
                    order.escrow_account_id,
                    order.account_id,
                    remaining_give,
                    currency_symbol,
                )

        # Emit market order cancelled event
        currency_symbol = await self.bank.currency_symbol(order.currency_id)
        exchange_currency_symbol = await self.bank.currency_symbol(
            order.exchange_currency_id
        )
        session_user_id = getattr(self.bank._session, "__user_id", None)
        await emit_market_event(
            EventType.MARKET_ORDER_CANCELLED,
            user_id=session_user_id,
            data={
                "order_id": order_id,
                "account_id": order.account_id,
                "base_currency": currency_symbol,
                "quote_currency": exchange_currency_symbol,
            },
        )

        # Create notification for order cancelled
        account = await self.bank._session.get(BankAccount, order.account_id)
        if account and account.user_id:
            await notify_order_cancelled(
                session=self.bank._session,
                user_id=account.user_id,
                order_id=order_id,
                currency=currency_symbol,
                exchange_currency=exchange_currency_symbol,
            )

    async def market_order(
        self,
        account_id: int,
        side: str,
        base_symbol: str,
        quote_symbol: str,
        amount: Decimal,
        slippage_percent: Decimal = Decimal("1.0"),
    ) -> Dict[str, Any]:
        """
        Execute a market order that fills immediately at the best available price.

        Args:
            account_id: The account to trade from
            side: 'buy' to buy base currency, 'sell' to sell base currency
            base_symbol: The base currency (e.g., 'BTC' in BTC/USD)
            quote_symbol: The quote currency (e.g., 'USD' in BTC/USD)
            amount: Amount to trade:
                - For 'buy': Amount in quote currency to spend
                - For 'sell': Amount in base currency to sell
            slippage_percent: Maximum acceptable slippage from current best price (default 1%)

        Returns:
            Dict with order details and fill information

        Permission logic:
        - MarketOrderCreateAsUser: Create orders for current user's accounts
        - MarketOrderCreateAsGroup: Create orders for accounts owned by users in groups
          where current user is admin
        - MarketOrderCreate: Create orders for any account (admin)
        """
        if side not in ("buy", "sell"):
            raise MarketError(
                ErrorCode.MarketIllegalValue, "Side must be 'buy' or 'sell'"
            )

        if amount <= 0:
            raise MarketError(ErrorCode.MarketIllegalValue, "Amount must be positive")

        if slippage_percent < 0 or slippage_percent > 100:
            raise MarketError(
                ErrorCode.MarketIllegalValue,
                "Slippage percent must be between 0 and 100",
            )

        # Get the order book to find the best price
        # Note: We temporarily skip auth for order book since we'll check create permission
        order_book = await self._get_order_book_internal(
            base_symbol, quote_symbol, limit=100
        )

        if side == "buy":
            # Buying base with quote - we need asks (sellers)
            if not order_book["asks"]:
                raise MarketError(
                    ErrorCode.MarketNoLiquidity,
                    f"No sell orders available for {base_symbol}/{quote_symbol}",
                )

            best_ask_price = Decimal(order_book["asks"][0]["price"])
            # Apply slippage - willing to pay up to slippage% more
            max_price = best_ask_price * (
                Decimal("1") + slippage_percent / Decimal("100")
            )

            # amount is in quote currency (how much USD to spend)
            # exchange_amount is in base currency (how much BTC to get)
            exchange_amount = amount / max_price

            order = await self.add_limit_order(
                account_id=account_id,
                currency_symbol=quote_symbol,  # Giving quote (USD)
                exchange_currency_symbol=base_symbol,  # Want base (BTC)
                amount=amount,  # Spending this much quote
                exchange_amount=exchange_amount,  # Want at least this much base
            )
        else:
            # Selling base for quote - we need bids (buyers)
            if not order_book["bids"]:
                raise MarketError(
                    ErrorCode.MarketNoLiquidity,
                    f"No buy orders available for {base_symbol}/{quote_symbol}",
                )

            best_bid_price = Decimal(order_book["bids"][0]["price"])
            # Apply slippage - willing to accept up to slippage% less
            min_price = best_bid_price * (
                Decimal("1") - slippage_percent / Decimal("100")
            )

            # amount is in base currency (how much BTC to sell)
            # exchange_amount is in quote currency (how much USD to get)
            exchange_amount = amount * min_price

            order = await self.add_limit_order(
                account_id=account_id,
                currency_symbol=base_symbol,  # Giving base (BTC)
                exchange_currency_symbol=quote_symbol,  # Want quote (USD)
                amount=amount,  # Selling this much base
                exchange_amount=exchange_amount,  # Want at least this much quote
            )

        # Calculate fill percentage
        fill_percent = (
            (order.fill_amount / order.exchange_amount * 100)
            if order.exchange_amount > 0
            else Decimal("0")
        )

        return {
            "order_id": order.id,
            "side": side,
            "base_symbol": base_symbol,
            "quote_symbol": quote_symbol,
            "requested_amount": str(amount),
            "fill_amount": str(order.fill_amount),
            "fill_percent": str(fill_percent),
            "fully_filled": order.fill_amount >= order.exchange_amount,
            "price_limit": str(max_price if side == "buy" else min_price),
            "order": {
                "id": order.id,
                "amount": str(order.amount),
                "exchange_amount": str(order.exchange_amount),
                "fill_amount": str(order.fill_amount),
                "cancelled": order.cancelled,
            },
        }

    async def _get_order_book_internal(
        self, base_symbol: str, quote_symbol: str, limit: int = 50
    ) -> Dict[str, Any]:
        """
        Internal method to get order book without authorization check.
        Used by market_order to check liquidity before placing order.
        """
        base_id = await self.bank._get_currency_id_by_symbol(base_symbol)
        quote_id = await self.bank._get_currency_id_by_symbol(quote_symbol)

        stmt = select(LimitOrder).where(
            LimitOrder.cancelled == False,
            LimitOrder.fill_amount < LimitOrder.exchange_amount,
            (
                (LimitOrder.currency_id == base_id)
                & (LimitOrder.exchange_currency_id == quote_id)
            )
            | (
                (LimitOrder.currency_id == quote_id)
                & (LimitOrder.exchange_currency_id == base_id)
            ),
        )
        res = await self.bank._session.exec(stmt)
        orders = res.all()

        bids = []
        asks = []

        for o in orders:
            remaining = o.exchange_amount - o.fill_amount
            if remaining <= 0:
                continue

            if o.currency_id == quote_id and o.exchange_currency_id == base_id:
                price = o.amount / o.exchange_amount
                base_remaining = remaining
                quote_amount = base_remaining * price
                bids.append(
                    {
                        "id": o.id,
                        "price": str(price),
                        "amount": str(base_remaining),
                        "total": str(quote_amount),
                        "account_id": o.account_id,
                        "timestamp": (
                            o.create_timestamp.isoformat()
                            if o.create_timestamp
                            else None
                        ),
                    }
                )
            elif o.currency_id == base_id and o.exchange_currency_id == quote_id:
                price = o.exchange_amount / o.amount
                base_remaining = remaining * (o.amount / o.exchange_amount)
                quote_amount = remaining
                asks.append(
                    {
                        "id": o.id,
                        "price": str(price),
                        "amount": str(base_remaining),
                        "total": str(quote_amount),
                        "account_id": o.account_id,
                        "timestamp": (
                            o.create_timestamp.isoformat()
                            if o.create_timestamp
                            else None
                        ),
                    }
                )

        bids.sort(key=lambda x: Decimal(x["price"]), reverse=True)
        asks.sort(key=lambda x: Decimal(x["price"]))

        return {
            "base": base_symbol,
            "quote": quote_symbol,
            "bids": bids[:limit],
            "asks": asks[:limit],
        }

    async def last_price(self, symbol1: str, symbol2: str) -> Optional[Decimal]:
        """
        Get the last traded price for a currency pair.

        Permission: MarketLastPriceGet
        """
        await authorize_database_session(
            self.bank._session, PermissionCode.MarketLastPriceGet
        )

        base_id = await self.bank._get_currency_id_by_symbol(symbol1)
        quote_id = await self.bank._get_currency_id_by_symbol(symbol2)
        # Query the last log for the pair
        stmt = (
            select(ExchangeLog)
            .where(
                (
                    (ExchangeLog.from_currency_id == base_id)
                    & (ExchangeLog.to_currency_id == quote_id)
                )
                | (
                    (ExchangeLog.from_currency_id == quote_id)
                    & (ExchangeLog.to_currency_id == base_id)
                )
            )
            .order_by(ExchangeLog.timestamp.desc(), ExchangeLog.id.desc())
            .limit(1)
        )
        res = await self.bank._session.exec(stmt)
        log = res.first()
        if log is None:
            return None
        if log.from_currency_id == base_id:
            return log.exchange_rate
        else:
            return Decimal("1") / log.exchange_rate

    async def _exchange(
        self,
        from_id: int,
        to_id: int,
        from_amount: Decimal,
        from_currency: str,
        to_amount: Decimal,
        to_currency: str,
    ):
        if from_currency == to_currency:
            raise MarketError(
                ErrorCode.MarketInvalidCurrency, "Currencies must be different"
            )
        if from_amount <= 0 or to_amount <= 0:
            raise MarketError(ErrorCode.MarketIllegalValue, "Amounts must be positive")
        from_net = from_amount - from_amount * self.fee
        to_net = to_amount - to_amount * self.fee
        from_fee = from_amount * self.fee
        to_fee = to_amount * self.fee

        # All transfers in _exchange are between escrow accounts (internal operations)
        # Use escrow system user for proper authorization
        async with escrow_context(self.bank._session):
            # Transfer net from from to to in from_currency
            if from_net > 0:
                await self.bank.transfer(from_id, to_id, from_net, from_currency)
            # Transfer fee from from to market in from_currency
            if from_fee > 0:
                market_id = await self.bank.account("__market__")
                await self.bank.transfer(from_id, market_id, from_fee, from_currency)
            # Transfer net from to to from in to_currency
            if to_net > 0:
                await self.bank.transfer(to_id, from_id, to_net, to_currency)
            # Transfer fee from to to market in to_currency
            if to_fee > 0:
                market_id = await self.bank.account("__market__")
                await self.bank.transfer(to_id, market_id, to_fee, to_currency)

        # Log the exchange
        from_currency_id = await self.bank._get_currency_id_by_symbol(from_currency)
        to_currency_id = await self.bank._get_currency_id_by_symbol(to_currency)

        # Build exchange log with optional backfill timestamp
        log_kwargs = {
            "from_account_id": from_id,
            "to_account_id": to_id,
            "from_currency_id": from_currency_id,
            "to_currency_id": to_currency_id,
            "from_amount": from_amount,
            "to_amount": to_amount,
            "from_fee": from_fee,
            "to_fee": to_fee,
            "exchange_rate": from_amount / to_amount,
        }

        # If backfill timestamp is set, use it instead of default (now)
        # This is ONLY for simulation/testing data generation
        if self._backfill_timestamp is not None:
            log_kwargs["timestamp"] = self._backfill_timestamp

        log = ExchangeLog(**log_kwargs)
        self.bank._session.add(log)
        await self.bank._session.commit()

        # Emit trade executed event
        await emit_market_event(
            EventType.MARKET_TRADE_EXECUTED,
            user_id=None,  # Internal trade, no specific user
            data={
                "from_account_id": from_id,
                "to_account_id": to_id,
                "from_currency": from_currency,
                "to_currency": to_currency,
                "base_currency": from_currency,
                "quote_currency": to_currency,
                "from_amount": str(from_amount),
                "to_amount": str(to_amount),
                "exchange_rate": str(from_amount / to_amount),
            },
        )

    async def _resolve_order_book(
        self, currency_symbol: str, exchange_currency_symbol: str
    ):
        currency_id = await self.bank._get_currency_id_by_symbol(currency_symbol)
        exchange_currency_id = await self.bank._get_currency_id_by_symbol(
            exchange_currency_symbol
        )

        base_id = currency_id
        quote_id = exchange_currency_id

        # Get all active orders for the pair
        stmt = select(LimitOrder).where(
            LimitOrder.cancelled == False,
            LimitOrder.fill_amount < LimitOrder.exchange_amount,
            (
                (LimitOrder.currency_id == base_id)
                & (LimitOrder.exchange_currency_id == quote_id)
            )
            | (
                (LimitOrder.currency_id == quote_id)
                & (LimitOrder.exchange_currency_id == base_id)
            ),
        )
        res = await self.bank._session.exec(stmt)
        orders = res.all()
        bids = []
        asks = []
        for o in orders:
            if o.currency_id == base_id and o.exchange_currency_id == quote_id:
                # Bid: give quote for base, price = amount (base) / exchange_amount (quote)
                p = o.amount / o.exchange_amount
                bids.append((p, o.create_timestamp, o))
            elif o.currency_id == quote_id and o.exchange_currency_id == base_id:
                # Ask: give base for quote, price = exchange_amount (quote) / amount (base)
                p = o.exchange_amount / o.amount
                asks.append((p, o.create_timestamp, o))

        # Sort bids descending p, ascending time
        bids.sort(key=lambda x: (-x[0], x[1]))
        # Sort asks ascending p, ascending time
        asks.sort(key=lambda x: (x[0], x[1]))

        while bids and asks and bids[0][0] >= asks[0][0]:
            bid_p, bid_time, bid_o = bids[0]
            ask_p, ask_time, ask_o = asks[0]
            # Determine fill price
            if bid_time < ask_time:
                fill_p = bid_p  # new ask, sell at bid price
            else:
                fill_p = ask_p  # new bid, buy at the ask price

            # Remaining and fill quantity in quote_id currency
            bid_remaining = bid_o.exchange_amount - bid_o.fill_amount
            ask_remaining = (
                ask_o.amount
                * (ask_o.exchange_amount - ask_o.fill_amount)
                / ask_o.exchange_amount
            )
            fill_quantity = min(bid_remaining, ask_remaining)

            # quote amount is in base_id currency
            quote_amount = fill_quantity * fill_p

            # The exchange
            bid_escrow = bid_o.escrow_account_id
            ask_escrow = ask_o.escrow_account_id
            from_amount = quote_amount
            from_currency = await self.bank.currency_symbol(base_id)
            to_amount = fill_quantity
            to_currency = await self.bank.currency_symbol(quote_id)
            await self._exchange(
                bid_escrow,
                ask_escrow,
                from_amount,
                from_currency,
                to_amount,
                to_currency,
            )

            # Transfer back to accounts from escrow using escrow system user
            async with escrow_context(self.bank._session):
                await self.bank.transfer(
                    bid_escrow,
                    bid_o.account_id,
                    to_amount - to_amount * self.fee,
                    to_currency,
                )
                await self.bank.transfer(
                    ask_escrow,
                    ask_o.account_id,
                    from_amount - from_amount * self.fee,
                    from_currency,
                )

            # Update fill
            bid_o.fill_amount = bid_o.fill_amount + fill_quantity
            ask_o.fill_amount = ask_o.fill_amount + quote_amount
            bid_o.fill_timestamp = datetime.now(timezone.utc)
            ask_o.fill_timestamp = datetime.now(timezone.utc)
            self.bank._session.add(bid_o)
            self.bank._session.add(ask_o)
            await self.bank._session.commit()

            # Create notifications for filled orders
            bid_account = await self.bank._session.get(BankAccount, bid_o.account_id)
            ask_account = await self.bank._session.get(BankAccount, ask_o.account_id)

            bid_fully_filled = bid_o.fill_amount >= bid_o.exchange_amount
            ask_fully_filled = ask_o.fill_amount >= ask_o.amount

            # Notify bid order owner
            if bid_account and bid_account.user_id:
                if bid_fully_filled:
                    await notify_order_complete(
                        session=self.bank._session,
                        user_id=bid_account.user_id,
                        order_id=bid_o.id,
                        total_amount=str(bid_o.exchange_amount),
                        currency=to_currency,
                        exchange_currency=from_currency,
                    )
                else:
                    await notify_order_filled(
                        session=self.bank._session,
                        user_id=bid_account.user_id,
                        order_id=bid_o.id,
                        filled_amount=str(fill_quantity),
                        currency=to_currency,
                        exchange_currency=from_currency,
                        price=str(fill_p),
                    )

            # Notify ask order owner
            if ask_account and ask_account.user_id:
                if ask_fully_filled:
                    await notify_order_complete(
                        session=self.bank._session,
                        user_id=ask_account.user_id,
                        order_id=ask_o.id,
                        total_amount=str(ask_o.amount),
                        currency=from_currency,
                        exchange_currency=to_currency,
                    )
                else:
                    await notify_order_filled(
                        session=self.bank._session,
                        user_id=ask_account.user_id,
                        order_id=ask_o.id,
                        filled_amount=str(quote_amount),
                        currency=from_currency,
                        exchange_currency=to_currency,
                        price=str(fill_p),
                    )

            # Remove if filled
            if bid_o.fill_amount >= bid_o.exchange_amount:
                bids.pop(0)
            else:
                bids[0] = (bid_p, bid_time, bid_o)
            if ask_o.fill_amount >= ask_o.amount:
                asks.pop(0)
            else:
                asks[0] = (ask_p, ask_time, ask_o)
