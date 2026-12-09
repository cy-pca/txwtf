"""
TX.WTF's verbs for state_exec programs (docs/roadmap/LIBCVC_INTEGRATION.md, LC1).

state_exec, libcvc's C++ port of the old ``txwtf.cfos``, runs the programs, through
``txwtf.cvc.run_dsl`` (docs/cfos_dsl.md). This module gives them TX.WTF's financial
verbs as natives, each a call of what the API does, as the caller. Two backends
carry them out:

- ``CoreBackend(engine, user_id)``: the core functions the API's routes call, in a
  session for that user (``get_session(engine, user_id=...)``), so the core's
  permission checks apply exactly as they do to the API;
- ``ClientBackend(client)``: the API itself, through txwtf-client, as the user the
  client is logged in as.

Values cross as the JSON API returns them: amounts and prices are decimal strings
(state_exec has no decimal type, and a float would round them), and records are
dicts. An amount argument may be a string, an int or a float (written as its
shortest repr), and must be positive. A refusal (an account that isn't the
caller's, a balance too small) is a ``PythonError`` the program can catch. Each
verb also has an ``-async`` form, ``(bank-balance-async ...)``, returning a future
for ``await``; ``DslPolicy.native_concurrency`` bounds how many run at once.

=====================================================  ==============================
verb                                                   API
=====================================================  ==============================
``(bank-accounts)``: the caller's account ids          ``GET /bank/accounts``
``(bank-currencies)``: currency symbols                ``GET /bank/currencies``
``(bank-balance account currency)``                    ``GET /bank/balance``
``(bank-transfer from to amount currency)``            ``POST /bank/transfer``
``(bank-ledger account [currency])``: entries          ``GET /bank/ledger``
``(market-last-price symbol1 symbol2)``: or nil        ``GET /market/last_price``
``(market-orders account [currency])``                 ``GET /market/orders``
``(market-limit-order account currency exchange-       ``POST /market/limit_order``
currency amount exchange-amount)``: the order
``(market-cancel-order order-id)``                     ``POST /market/limit_order/cancel``
=====================================================  ==============================
"""

from contextlib import asynccontextmanager
from decimal import Decimal, InvalidOperation
from typing import Dict, List, Optional

from txwtf.cvc import DslPolicy, Native, run_dsl


def _amount(value) -> Decimal:
    """An amount argument: a decimal string, an int or a float."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise TypeError(f"an amount is a string or a number, not {value!r}")
    try:
        amount = Decimal(repr(value) if isinstance(value, float) else str(value))
    except InvalidOperation:
        amount = None
    if amount is None or not amount.is_finite():
        raise ValueError(f"{value!r} is not an amount")
    if amount <= 0:
        raise ValueError(f"an amount must be positive, not {value!r}")
    return amount


def _int(value, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{what} is an int, not {value!r}")
    return value


def _str(value, what: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{what} is a string, not {value!r}")
    return value


class CoreBackend:
    """The verbs as the API's routes run them: the same core calls, in a session
    for ``user_id``.

    ``user_id`` must be a user the caller has authenticated, as the API's
    ``JWTBearer`` does before a route opens its session: this class trusts it. It
    refuses the system user (``SYSTEM_USER_ID``, whose sessions bypass the
    permission checks), and anything that isn't a user id."""

    def __init__(self, engine, user_id: int):
        from txwtf.core.db import SYSTEM_USER_ID

        if isinstance(user_id, bool) or not isinstance(user_id, int):
            raise TypeError(f"CoreBackend: user_id must be an int, not {user_id!r}")
        if user_id == SYSTEM_USER_ID or user_id < 0:
            raise ValueError(f"CoreBackend: {user_id} is not a user to act for")
        self.engine = engine
        self.user_id = user_id

    @asynccontextmanager
    async def _bank(self):
        from txwtf.core.bank import Bank
        from txwtf.core.db import get_session

        async with get_session(self.engine, user_id=self.user_id) as session:
            yield Bank(session)

    @asynccontextmanager
    async def _market(self):
        from txwtf.core.mkt import MARKET_FEE, Market

        async with self._bank() as bank:
            yield Market(bank, MARKET_FEE)

    async def accounts(self) -> List[int]:
        async with self._bank() as bank:
            return await bank.accounts(None, True)

    async def currencies(self) -> List[str]:
        async with self._bank() as bank:
            return await bank.currencies()

    async def balance(self, account_id: int, currency: str) -> str:
        async with self._bank() as bank:
            return str(await bank.balance(account_id, currency))

    async def transfer(self, src: int, dst: int, amount: Decimal, currency: str):
        async with self._bank() as bank:
            await bank.transfer(src, dst, amount, currency)

    async def ledger(self, account_id: int, currency: Optional[str]) -> List[dict]:
        async with self._bank() as bank:
            entries = await bank.ledger(account_id, currency)
            return [e.model_dump(mode="json") for e in entries]

    async def last_price(self, symbol1: str, symbol2: str) -> Optional[str]:
        async with self._market() as market:
            price = await market.last_price(symbol1, symbol2)
            return str(price) if price is not None else None

    async def orders(self, account_id: int, currency: Optional[str]) -> List[dict]:
        async with self._market() as market:
            orders = await market.list_orders(account_id, currency)
            return [o.model_dump(mode="json") for o in orders]

    async def limit_order(
        self,
        account_id: int,
        currency: str,
        exchange_currency: str,
        amount: Decimal,
        exchange_amount: Decimal,
    ) -> dict:
        async with self._market() as market:
            order = await market.add_limit_order(
                account_id, currency, exchange_currency, amount, exchange_amount
            )
            return order.model_dump(mode="json")

    async def cancel_order(self, order_id: int):
        async with self._market() as market:
            await market.cancel_limit_order(order_id)


class ClientBackend:
    """The verbs through the API, as ``client`` (a logged-in TxwtfClient)."""

    def __init__(self, client):
        self.client = client

    async def accounts(self) -> List[int]:
        return await self.client.bank.accounts(current_user_only=True)

    async def currencies(self) -> List[str]:
        return await self.client.bank.currencies()

    async def balance(self, account_id: int, currency: str) -> str:
        return str(await self.client.bank.balance(account_id, currency))

    async def transfer(self, src: int, dst: int, amount: Decimal, currency: str):
        await self.client.bank.transfer(src, dst, amount, currency)

    async def ledger(self, account_id: int, currency: Optional[str]) -> List[dict]:
        return await self.client.bank.ledger(account_id, currency)

    async def last_price(self, symbol1: str, symbol2: str) -> Optional[str]:
        return await self.client.market.last_price(symbol1, symbol2)

    async def orders(self, account_id: int, currency: Optional[str]) -> List[dict]:
        return await self.client.market.list_orders(account_id, currency)

    async def limit_order(
        self,
        account_id: int,
        currency: str,
        exchange_currency: str,
        amount: Decimal,
        exchange_amount: Decimal,
    ) -> dict:
        return await self.client.market.limit_order(
            account_id, currency, exchange_currency, amount, exchange_amount
        )

    async def cancel_order(self, order_id: int):
        await self.client.market.cancel_limit_order(order_id)


def natives(backend) -> Dict[str, Native]:
    """The verbs as ``run_dsl`` natives over ``backend``."""

    async def bank_accounts():
        return await backend.accounts()

    async def bank_currencies():
        return await backend.currencies()

    async def bank_balance(account, currency):
        return await backend.balance(
            _int(account, "account"), _str(currency, "currency")
        )

    async def bank_transfer(src, dst, amount, currency):
        await backend.transfer(
            _int(src, "from"),
            _int(dst, "to"),
            _amount(amount),
            _str(currency, "currency"),
        )
        return None

    async def bank_ledger(account, currency=None):
        if currency is not None:
            _str(currency, "currency")
        return await backend.ledger(_int(account, "account"), currency)

    async def market_last_price(symbol1, symbol2):
        return await backend.last_price(
            _str(symbol1, "symbol1"), _str(symbol2, "symbol2")
        )

    async def market_orders(account, currency=None):
        if currency is not None:
            _str(currency, "currency")
        return await backend.orders(_int(account, "account"), currency)

    async def market_limit_order(
        account, currency, exchange_currency, amount, exchange_amount
    ):
        return await backend.limit_order(
            _int(account, "account"),
            _str(currency, "currency"),
            _str(exchange_currency, "exchange currency"),
            _amount(amount),
            _amount(exchange_amount),
        )

    async def market_cancel_order(order_id):
        await backend.cancel_order(_int(order_id, "order"))
        return None

    return {
        "bank-accounts": bank_accounts,
        "bank-currencies": bank_currencies,
        "bank-balance": bank_balance,
        "bank-transfer": bank_transfer,
        "bank-ledger": bank_ledger,
        "market-last-price": market_last_price,
        "market-orders": market_orders,
        "market-limit-order": market_limit_order,
        "market-cancel-order": market_cancel_order,
    }


async def run(src: str, backend, policy: Optional[DslPolicy] = None) -> str:
    """Run the program ``src`` with TX.WTF's verbs over ``backend``."""
    return await run_dsl(src, policy, natives(backend))


__all__ = ["ClientBackend", "CoreBackend", "VERBS", "natives", "run"]

# Every verb's name, for docs and tests.
VERBS: List[str] = sorted(natives(None))
