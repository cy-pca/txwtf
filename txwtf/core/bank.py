from decimal import Decimal
import re
from typing import List, Optional

from sqlalchemy.exc import IntegrityError
from sqlmodel import func, select
from sqlmodel.ext.asyncio.session import AsyncSession

from txwtf.core.codes import PermissionCode, ErrorCode
from txwtf.core.errors import BankError, PermissionError
from txwtf.core import authorize_database_session, _is_user_group_admin_of
from txwtf.core.events import emit_bank_event, EventType
from txwtf.core.model import (
    BankAccount,
    BankAccountCurrency,
    Currency,
    LedgerEntry,
    User,
)
from txwtf.core.notification import notify_transfer_sent, notify_transfer_received


class Bank:
    def __init__(self, session: AsyncSession):
        self._session = session

    async def _get_or_create_account(
        self, account_id: int, for_user_id: Optional[int] = None
    ) -> BankAccount:
        """Get or create a bank account.

        If the account doesn't exist and for_user_id is provided, creates it for that user.
        Otherwise creates it for the current session user.

        Permission levels for creation:
        - Own account: BankAccountsCreate
        - Account for user in group where current user is admin: BankAccountsCreateForAnotherUserInGroup
        - Account for any user: BankAccountsCreateForAnotherUser
        """
        acc = await self._session.get(BankAccount, account_id)
        if not acc:
            session_user_id = 1
            if hasattr(self._session, "__user_id"):
                session_user_id = getattr(self._session, "__user_id")

            target_user_id = for_user_id if for_user_id is not None else session_user_id

            # Check permissions based on who we're creating the account for
            if target_user_id == session_user_id:
                await authorize_database_session(
                    self._session, PermissionCode.BankAccountsCreate
                )
            elif await _is_user_group_admin_of(
                self._session, session_user_id, target_user_id
            ):
                try:
                    await authorize_database_session(
                        self._session,
                        PermissionCode.BankAccountsCreateForAnotherUserInGroup,
                    )
                except PermissionError:
                    await authorize_database_session(
                        self._session, PermissionCode.BankAccountsCreateForAnotherUser
                    )
            else:
                await authorize_database_session(
                    self._session, PermissionCode.BankAccountsCreateForAnotherUser
                )

            acc = BankAccount(id=account_id, user_id=target_user_id, enabled=True)
            self._session.add(acc)
            await self._session.commit()
            await self._session.refresh(acc)
        if acc.name is None:
            acc.name = f"user{account_id}"
            self._session.add(acc)
            await self._session.commit()
            await self._session.refresh(acc)
        return acc

    async def create_account_for_user(
        self, account_id: int, user_id: int
    ) -> BankAccount:
        """Create a bank account for a specific user.

        Permission levels:
        - User in a group where current user is admin: BankAccountsCreateForAnotherUserInGroup
        - Any user: BankAccountsCreateForAnotherUser
        """
        return await self._get_or_create_account(account_id, for_user_id=user_id)

    async def _get_currency_id_by_symbol(self, symbol: str) -> int:
        stmt = select(Currency.id).where(Currency.symbol == symbol)
        cid = await self._session.scalar(stmt)
        if cid is None:
            await authorize_database_session(
                self._session, PermissionCode.BankCurrencyCreate
            )
            cur = Currency(symbol=symbol)
            self._session.add(cur)
            await self._session.commit()
            await self._session.refresh(cur)
            return cur.id
        return cid

    async def _get_or_create_account_currency(
        self, account_id: int, currency_symbol: str
    ) -> BankAccountCurrency:
        currency_id = await self._get_currency_id_by_symbol(currency_symbol)
        stmt = select(BankAccountCurrency).where(
            BankAccountCurrency.account_id == account_id,
            BankAccountCurrency.currency_id == currency_id,
        )
        res = await self._session.exec(stmt)
        ac = res.first()
        if not ac:
            ac = BankAccountCurrency(account_id=account_id, currency_id=currency_id)
            self._session.add(ac)
            try:
                await self._session.commit()
            except IntegrityError:
                # Another transaction created the same row first; roll back and fetch it
                await self._session.rollback()
            ac = await self._session.get(BankAccountCurrency, (account_id, currency_id))
            if ac is None:
                raise BankError(
                    ErrorCode.BankAccountInvalid,
                    f"Unable to load currency {currency_symbol} for account {account_id}",
                )
        return ac

    async def _get_balance(self, account_id: int, currency_symbol: str) -> Decimal:
        currency_id = await self._get_currency_id_by_symbol(currency_symbol)
        credits_stmt = select(func.sum(LedgerEntry.amount)).where(
            LedgerEntry.account_id == account_id,
            LedgerEntry.currency_id == currency_id,
            LedgerEntry.is_credit == True,
        )
        debits_stmt = select(func.sum(LedgerEntry.amount)).where(
            LedgerEntry.account_id == account_id,
            LedgerEntry.currency_id == currency_id,
            LedgerEntry.is_credit == False,
        )
        credits = await self._session.scalar(credits_stmt) or Decimal("0")
        debits = await self._session.scalar(debits_stmt) or Decimal("0")
        return credits - debits

    async def transfer(
        self, from_id: int, to_id: int, amount: Decimal, currency_symbol: str
    ):
        """
        Transfer currency balance from one account to another.

        Permission logic:
        - BankAccountTransferAsUser: Transfer from the current user's own account
        - BankAccountTransferAsGroup: Transfer from accounts owned by users in groups
          where the current user is a group admin
        - BankAccountTransfer: Transfer between any arbitrary accounts (super admin)
        """
        if amount <= 0:
            raise BankError(
                ErrorCode.BankAccountInvalidAmount, "Amount must be positive"
            )

        currency_id = await self._get_currency_id_by_symbol(currency_symbol)
        from_acc = await self._get_or_create_account(from_id)
        to_acc = await self._get_or_create_account(to_id)

        if hasattr(self._session, "__user_id"):
            current_user_id = getattr(self._session, "__user_id")

            if from_acc.user_id == current_user_id:
                # Transferring from own account
                await authorize_database_session(
                    self._session, PermissionCode.BankAccountTransferAsUser
                )
            elif await _is_user_group_admin_of(
                self._session, current_user_id, from_acc.user_id
            ):
                # Transferring from an account owned by a user in a group where
                # current user is admin
                await authorize_database_session(
                    self._session, PermissionCode.BankAccountTransferAsGroup
                )
            else:
                # Transferring from arbitrary account - requires full permission
                await authorize_database_session(
                    self._session, PermissionCode.BankAccountTransfer
                )

        if not from_acc.enabled or not to_acc.enabled:
            raise BankError(
                ErrorCode.BankAccountDisabled, "One or both accounts are disabled"
            )

        from_ac = await self._get_or_create_account_currency(from_id, currency_symbol)
        to_ac = await self._get_or_create_account_currency(to_id, currency_symbol)

        # Serialize concurrent debits from the same source account+currency to
        # close the check-then-write overdraft / double-spend race. Acquire a
        # row lock on the source BankAccountCurrency row (SELECT ... FOR UPDATE)
        # and hold it through the non-negative-balance check and the ledger
        # append below. There is no intermediate commit between here and the
        # single commit that writes the debit/credit rows, so a concurrent
        # transfer debiting the same source blocks on this lock until we commit
        # and then observes the updated balance. Each transfer only ever locks
        # its own source row, so no lock cycle (deadlock) is possible. On SQLite
        # FOR UPDATE is a harmless no-op (writes are already serialized); on
        # PostgreSQL / MySQL it enforces the lock.
        lock_stmt = (
            select(BankAccountCurrency)
            .where(
                BankAccountCurrency.account_id == from_id,
                BankAccountCurrency.currency_id == currency_id,
            )
            .with_for_update()
        )
        locked_from_ac = (await self._session.exec(lock_stmt)).first()
        if locked_from_ac is None:
            # The source BankAccountCurrency row was created and committed by
            # ``_get_or_create_account_currency`` above, so a missing row here
            # means the lock was NOT acquired. Never fall through and run the
            # balance check unlocked (that silently reopens the check-then-write
            # overdraft / double-spend race this lock exists to close).
            raise BankError(
                ErrorCode.BankAccountInvalid,
                f"Unable to lock source currency {currency_symbol} "
                f"for account {from_id}",
            )
        from_ac = locked_from_ac

        # TODO(security): on MySQL under the default REPEATABLE-READ isolation
        # this SELECT ... FOR UPDATE locks the row but the subsequent ledger-sum
        # balance read can still observe a snapshot; production runs on
        # PostgreSQL (where the FOR UPDATE + read-committed ledger read is
        # correct). MySQL deployments need SERIALIZABLE isolation or a locking
        # ledger read to be race-free.
        from_balance = await self._get_balance(from_id, currency_symbol)
        to_balance = await self._get_balance(to_id, currency_symbol)
        new_from_balance = from_balance - amount
        new_to_balance = to_balance + amount
        if new_from_balance < Decimal("0"):
            if not from_ac.allow_negative:
                raise BankError(
                    ErrorCode.BankAccountNegativeBalanceDenied,
                    "Negative balance not allowed for sender",
                )
            if new_from_balance < -from_ac.negative_limit:
                raise BankError(
                    ErrorCode.BankAccountNegativeBalanceLimitExceeded,
                    "Exceeds negative limit for sender",
                )
        if new_to_balance < Decimal("0"):
            if not to_ac.allow_negative:
                raise BankError(
                    ErrorCode.BankAccountNegativeBalanceDenied,
                    "Negative balance not allowed for receiver",
                )
            if new_to_balance < -to_ac.negative_limit:
                raise BankError(
                    ErrorCode.BankAccountNegativeBalanceLimitExceeded,
                    "Exceeds negative limit for receiver",
                )
        debit_entry = LedgerEntry(
            account_id=from_id,
            currency_id=currency_id,
            is_credit=False,
            amount=amount,
            counterparty=to_id,
        )
        credit_entry = LedgerEntry(
            account_id=to_id,
            currency_id=currency_id,
            is_credit=True,
            amount=amount,
            counterparty=from_id,
        )
        self._session.add(debit_entry)
        self._session.add(credit_entry)
        await self._session.commit()

        # Emit bank transfer event
        session_user_id = getattr(self._session, "__user_id", None)
        target_ids = [
            uid for uid in [from_acc.user_id, to_acc.user_id] if uid is not None
        ]
        if from_acc.user_id == to_acc.user_id:
            target_ids = [from_acc.user_id] if from_acc.user_id is not None else []
        await emit_bank_event(
            EventType.BANK_TRANSFER,
            user_id=session_user_id or 0,
            data={
                "from_account_id": from_id,
                "to_account_id": to_id,
                "amount": str(amount),
                "currency": currency_symbol,
            },
            target_user_ids=target_ids if target_ids else None,
        )

        # Emit balance changed events for both involved accounts
        new_from_balance = await self._get_balance(from_id, currency_symbol)
        new_to_balance = await self._get_balance(to_id, currency_symbol)

        if from_acc.user_id is not None:
            await emit_bank_event(
                EventType.BANK_BALANCE_CHANGED,
                user_id=from_acc.user_id,
                data={
                    "account_id": from_id,
                    "currency": currency_symbol,
                    "balance": str(new_from_balance),
                },
                target_user_ids=[from_acc.user_id],
            )

        if to_acc.user_id is not None and to_acc.user_id != from_acc.user_id:
            await emit_bank_event(
                EventType.BANK_BALANCE_CHANGED,
                user_id=to_acc.user_id,
                data={
                    "account_id": to_id,
                    "currency": currency_symbol,
                    "balance": str(new_to_balance),
                },
                target_user_ids=[to_acc.user_id],
            )

        # Create notifications for transfer participants (skip internal/system accounts)
        # Don't notify for transfers to/from the same user or system accounts
        from_user = (
            await self._session.get(User, from_acc.user_id)
            if from_acc.user_id
            else None
        )
        to_user = (
            await self._session.get(User, to_acc.user_id) if to_acc.user_id else None
        )

        # Skip notification for system users (escrow, market, etc.) and self-transfers
        is_from_system = from_user and from_user.username.startswith("__")
        is_to_system = to_user and to_user.username.startswith("__")
        is_self_transfer = from_acc.user_id == to_acc.user_id

        if (
            from_acc.user_id
            and from_user
            and not is_from_system
            and not is_self_transfer
        ):
            await notify_transfer_sent(
                session=self._session,
                user_id=from_acc.user_id,
                to_account_id=to_id,
                amount=str(amount),
                currency=currency_symbol,
                to_username=to_user.username if to_user and not is_to_system else None,
            )

        if to_acc.user_id and to_user and not is_to_system and not is_self_transfer:
            await notify_transfer_received(
                session=self._session,
                user_id=to_acc.user_id,
                from_account_id=from_id,
                amount=str(amount),
                currency=currency_symbol,
                from_username=(
                    from_user.username if from_user and not is_from_system else None
                ),
            )

    async def balance(self, account_id: int, currency_symbol: str) -> Decimal:
        """
        Given an account id and currency symbol, returns a balance.

        Permission levels:
        - Own account: BankAccountBalanceAsUser
        - Account of user in a group where current user is admin: BankAccountBalanceAsGroup
        - Any account: BankAccountBalance
        """
        acc = await self._get_or_create_account(account_id)

        if hasattr(self._session, "__user_id"):
            session_user_id = getattr(self._session, "__user_id")
            if acc.user_id == session_user_id:
                await authorize_database_session(
                    self._session, PermissionCode.BankAccountBalanceAsUser
                )
            elif await _is_user_group_admin_of(
                self._session, session_user_id, acc.user_id
            ):
                await authorize_database_session(
                    self._session, PermissionCode.BankAccountBalanceAsGroup
                )
            else:
                await authorize_database_session(
                    self._session, PermissionCode.BankAccountBalance
                )

        return await self._get_balance(account_id, currency_symbol)

    async def accounts(
        self, pattern: Optional[str] = None, current_user_only=False, group_only=False
    ) -> List[int]:
        """
        Return accounts matching an optional pattern.

        Permission levels:
        - Own accounts: BankAccountsAsUser (current_user_only=True)
        - Accounts of users in groups where current user is admin: BankAccountsAsGroup (group_only=True)
        - All accounts: BankAccountsGet
        """
        session_user_id = getattr(self._session, "__user_id", None)

        if current_user_only:
            await authorize_database_session(
                self._session, PermissionCode.BankAccountsAsUser
            )
            stmt = select(BankAccount.id, BankAccount.name)
            if session_user_id is not None:
                stmt = stmt.where(BankAccount.user_id == session_user_id)
            res = await self._session.exec(stmt)
            accounts_data = res.fetchall()
        elif group_only:
            await authorize_database_session(
                self._session, PermissionCode.BankAccountsAsGroup
            )
            # Get all accounts for users in groups where current user is admin
            stmt = select(BankAccount.id, BankAccount.name, BankAccount.user_id)
            res = await self._session.exec(stmt)
            accounts_data_raw = res.fetchall()
            # Filter to accounts where current user is group admin of the owner
            accounts_data = []
            for row in accounts_data_raw:
                if row.user_id == session_user_id:
                    accounts_data.append(row)
                elif await _is_user_group_admin_of(
                    self._session, session_user_id, row.user_id
                ):
                    accounts_data.append(row)
        else:
            await authorize_database_session(
                self._session, PermissionCode.BankAccountsGet
            )
            stmt = select(BankAccount.id, BankAccount.name)
            res = await self._session.exec(stmt)
            accounts_data = res.fetchall()

        all_ids = [row.id for row in accounts_data]
        if pattern:
            regex = re.compile(pattern)
            return [acc_id for acc_id in all_ids if regex.match(str(acc_id))]
        return all_ids

    async def currencies(self) -> List[str]:
        """
        Return currencies known to the system.
        """
        # TODO: make a user and group version of this
        await authorize_database_session(self._session, PermissionCode.BankCurrencies)
        stmt = select(Currency.symbol)
        res = await self._session.exec(stmt)
        return [row for row in res.fetchall()]

    async def num_accounts(self, current_user_only=False, group_only=False) -> int:
        """
        Return number of accounts.

        Permission levels:
        - Own accounts: BankAccountsNumberAsUser (current_user_only=True)
        - Accounts of users in groups where current user is admin: BankAccountsNumberAsGroup (group_only=True)
        - All accounts: BankAccountsNumber
        """
        session_user_id = getattr(self._session, "__user_id", None)

        if current_user_only:
            await authorize_database_session(
                self._session, PermissionCode.BankAccountsNumberAsUser
            )
            stmt = select(func.count(BankAccount.id.distinct()))
            if session_user_id is not None:
                stmt = stmt.where(BankAccount.user_id == session_user_id)
            return await self._session.scalar(stmt)
        elif group_only:
            await authorize_database_session(
                self._session, PermissionCode.BankAccountsNumberAsGroup
            )
            # Count accounts for users in groups where current user is admin
            stmt = select(BankAccount.id, BankAccount.user_id)
            res = await self._session.exec(stmt)
            accounts_data = res.fetchall()
            count = 0
            for row in accounts_data:
                if row.user_id == session_user_id:
                    count += 1
                elif await _is_user_group_admin_of(
                    self._session, session_user_id, row.user_id
                ):
                    count += 1
            return count
        else:
            await authorize_database_session(
                self._session, PermissionCode.BankAccountsNumber
            )
            stmt = select(func.count(BankAccount.id.distinct()))
            return await self._session.scalar(stmt)

    async def allow_negative(
        self,
        account_id: int,
        currency_symbol: str,
        allow: bool,
        limit: Optional[Decimal] = Decimal("0"),
    ):
        """
        Set allow negative flag and negative limit.
        """
        await authorize_database_session(
            self._session, PermissionCode.BankAccountAllowNegative
        )
        if limit < 0:
            raise BankError(
                ErrorCode.BankAccountNegativeInvalidLimit, "Limit must be non-negative"
            )
        await self._get_or_create_account(account_id)
        ac = await self._get_or_create_account_currency(account_id, currency_symbol)
        ac.allow_negative = allow
        if limit is not None:
            ac.negative_limit = limit
        await self._session.commit()

    async def enable(self, account_id: int):
        """
        Enable bank account.

        Permission levels:
        - Account of user in a group where current user is admin: BankAccountEnableFlagAsGroup
        - Any account: BankAccountEnableFlag
        """
        acc = await self._get_or_create_account(account_id)

        if hasattr(self._session, "__user_id"):
            session_user_id = getattr(self._session, "__user_id")
            if await _is_user_group_admin_of(
                self._session, session_user_id, acc.user_id
            ):
                await authorize_database_session(
                    self._session, PermissionCode.BankAccountEnableFlagAsGroup
                )
            else:
                await authorize_database_session(
                    self._session, PermissionCode.BankAccountEnableFlag
                )
        else:
            await authorize_database_session(
                self._session, PermissionCode.BankAccountEnableFlag
            )

        acc.enabled = True
        await self._session.commit()

    async def disable(self, account_id: int):
        """
        Disable bank account.

        Permission levels:
        - Account of user in a group where current user is admin: BankAccountEnableFlagAsGroup
        - Any account: BankAccountEnableFlag
        """
        acc = await self._get_or_create_account(account_id)

        if hasattr(self._session, "__user_id"):
            session_user_id = getattr(self._session, "__user_id")
            if await _is_user_group_admin_of(
                self._session, session_user_id, acc.user_id
            ):
                await authorize_database_session(
                    self._session, PermissionCode.BankAccountEnableFlagAsGroup
                )
            else:
                await authorize_database_session(
                    self._session, PermissionCode.BankAccountEnableFlag
                )
        else:
            await authorize_database_session(
                self._session, PermissionCode.BankAccountEnableFlag
            )

        acc.enabled = False
        await self._session.commit()

    async def set_name(self, account_id: int, name: str):
        """
        Set an account name.

        Permission levels:
        - Own account: BankAccountModifyNameAsUser
        - Account of user in a group where current user is admin: BankAccountModifyNameAsGroup
        - Any account: BankAccountModifyName
        """
        acc = await self._get_or_create_account(account_id)

        if hasattr(self._session, "__user_id"):
            session_user_id = getattr(self._session, "__user_id")
            if acc.user_id == session_user_id:
                await authorize_database_session(
                    self._session, PermissionCode.BankAccountModifyNameAsUser
                )
            elif await _is_user_group_admin_of(
                self._session, session_user_id, acc.user_id
            ):
                await authorize_database_session(
                    self._session, PermissionCode.BankAccountModifyNameAsGroup
                )
            else:
                await authorize_database_session(
                    self._session, PermissionCode.BankAccountModifyName
                )

        # Check uniqueness
        stmt = select(BankAccount).where(
            BankAccount.name == name, BankAccount.id != account_id
        )
        res = await self._session.exec(stmt)
        if res.first():
            raise BankError(
                ErrorCode.BankAccountInvalidName,
                f"BankAccount name '{name}' is already taken",
            )
        acc.name = name
        await self._session.commit()

    async def get_name(self, account_id: int) -> Optional[str]:
        """
        Return a name given an account id.

        Permission levels:
        - Own account: BankAccountGetNameAsUser
        - Account of user in a group where current user is admin: BankAccountGetNameAsGroup
        - Any account: BankAccountGetName
        """
        acc = await self._get_or_create_account(account_id)

        if hasattr(self._session, "__user_id"):
            session_user_id = getattr(self._session, "__user_id")
            if acc.user_id == session_user_id:
                await authorize_database_session(
                    self._session, PermissionCode.BankAccountGetNameAsUser
                )
            elif await _is_user_group_admin_of(
                self._session, session_user_id, acc.user_id
            ):
                await authorize_database_session(
                    self._session, PermissionCode.BankAccountGetNameAsGroup
                )
            else:
                await authorize_database_session(
                    self._session, PermissionCode.BankAccountGetName
                )

        return acc.name

    async def set_currency_description(self, currency_symbol: str, description: str):
        """
        Sets a description for a currency.

        Permission levels:
        - Own currency: BankCurrencyModifyDescriptionAsUser
        - Currency owned by user in a group where current user is admin: BankCurrencyModifyDescriptionAsGroup
        - Any currency: BankCurrencyModifyDescription
        """
        await authorize_database_session(
            self._session, PermissionCode.BankCurrencyGetDescription
        )

        stmt = select(Currency).where(Currency.symbol == currency_symbol)
        res = await self._session.exec(stmt)
        cur = res.first()
        if not cur:
            await authorize_database_session(
                self._session, PermissionCode.BankCurrencyCreate
            )
            user_id = 1
            if hasattr(self._session, "__user_id"):
                user_id = getattr(self._session, "__user_id")
            cur = Currency(
                symbol=currency_symbol, description=description, user_id=user_id
            )
            self._session.add(cur)
        else:
            if hasattr(self._session, "__user_id"):
                session_user_id = getattr(self._session, "__user_id")
                if cur.user_id == session_user_id:
                    await authorize_database_session(
                        self._session,
                        PermissionCode.BankCurrencyModifyDescriptionAsUser,
                    )
                elif await _is_user_group_admin_of(
                    self._session, session_user_id, cur.user_id
                ):
                    await authorize_database_session(
                        self._session,
                        PermissionCode.BankCurrencyModifyDescriptionAsGroup,
                    )
                else:
                    await authorize_database_session(
                        self._session, PermissionCode.BankCurrencyModifyDescription
                    )
            cur.description = description
        await self._session.commit()

    async def currency_description(self, currency_symbol: str) -> str:
        """
        Get a description for a currency.
        """
        await authorize_database_session(
            self._session, PermissionCode.BankCurrencyGetDescription
        )

        stmt = select(Currency.description).where(Currency.symbol == currency_symbol)
        desc = await self._session.scalar(stmt)
        if desc is None:
            await authorize_database_session(
                self._session, PermissionCode.BankCurrencyCreate
            )
            cur = Currency(symbol=currency_symbol, description="")
            self._session.add(cur)
            await self._session.commit()
            desc = ""
        return desc

    async def currency_symbol(self, currency_id: int) -> str:
        """
        Return a currency symbol given a currency id.
        """
        stmt = select(Currency.symbol).where(Currency.id == currency_id)
        symbol = await self._session.scalar(stmt)
        if symbol is None:
            raise BankError(ErrorCode.BankAccountInvalidCurrency, "Currency not found")
        return symbol

    async def currency_id(self, currency_symbol: str) -> int:
        """
        Return a currency id given a currency symbol.
        """
        stmt = select(Currency.id).where(Currency.symbol == currency_symbol)
        symbol = await self._session.scalar(stmt)
        if symbol is None:
            raise BankError(ErrorCode.BankAccountInvalidCurrency, "Currency not found")
        return symbol

    async def ledger(
        self, account_id: int, currency_symbol: Optional[str] = None
    ) -> List[LedgerEntry]:
        """
        Given an account id and currency symbol, returns the ledger associated with each.

        Permission levels:
        - Own account: BankAccountLedgerGetAsUser
        - Account of user in a group where current user is admin: BankAccountLedgerGetAsGroup
        - Any account: BankAccountLedgerGet
        """
        # TODO: paginate when it gets large
        account = await self._get_or_create_account(account_id)

        if hasattr(self._session, "__user_id"):
            session_user_id = getattr(self._session, "__user_id")
            if account.user_id == session_user_id:
                await authorize_database_session(
                    self._session, PermissionCode.BankAccountLedgerGetAsUser
                )
            elif await _is_user_group_admin_of(
                self._session, session_user_id, account.user_id
            ):
                await authorize_database_session(
                    self._session, PermissionCode.BankAccountLedgerGetAsGroup
                )
            else:
                await authorize_database_session(
                    self._session, PermissionCode.BankAccountLedgerGet
                )

        stmt = select(LedgerEntry).where(LedgerEntry.account_id == account_id)
        if currency_symbol:
            currency_id = await self._get_currency_id_by_symbol(currency_symbol)
            stmt = stmt.where(LedgerEntry.currency_id == currency_id)
        stmt = stmt.order_by(LedgerEntry.timestamp)
        res = await self._session.exec(stmt)
        return res.all()

    async def ledger_paginated(
        self,
        account_id: int,
        currency_symbol: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
        order_desc: bool = True,
    ) -> dict:
        """
        Given an account id and currency symbol, returns a paginated ledger.

        Returns a dict with:
        - entries: List of ledger entries
        - total_count: Total number of matching entries
        - limit: The limit used
        - offset: The offset used

        Permission levels:
        - Own account: BankAccountLedgerGetAsUser
        - Account of user in a group where current user is admin: BankAccountLedgerGetAsGroup
        - Any account: BankAccountLedgerGet
        """
        from sqlalchemy import func

        account = await self._get_or_create_account(account_id)

        if hasattr(self._session, "__user_id"):
            session_user_id = getattr(self._session, "__user_id")
            if account.user_id == session_user_id:
                await authorize_database_session(
                    self._session, PermissionCode.BankAccountLedgerGetAsUser
                )
            elif await _is_user_group_admin_of(
                self._session, session_user_id, account.user_id
            ):
                await authorize_database_session(
                    self._session, PermissionCode.BankAccountLedgerGetAsGroup
                )
            else:
                await authorize_database_session(
                    self._session, PermissionCode.BankAccountLedgerGet
                )

        # Base query for count and data
        base_where = LedgerEntry.account_id == account_id
        if currency_symbol:
            currency_id = await self._get_currency_id_by_symbol(currency_symbol)
            base_where = (LedgerEntry.account_id == account_id) & (
                LedgerEntry.currency_id == currency_id
            )

        # Get total count
        count_stmt = select(func.count()).select_from(LedgerEntry).where(base_where)
        total_count = await self._session.scalar(count_stmt) or 0

        # Get paginated data
        stmt = select(LedgerEntry).where(base_where)
        if order_desc:
            stmt = stmt.order_by(LedgerEntry.timestamp.desc())
        else:
            stmt = stmt.order_by(LedgerEntry.timestamp.asc())
        stmt = stmt.limit(limit).offset(offset)

        res = await self._session.exec(stmt)
        entries = res.all()

        return {
            "entries": entries,
            "total_count": total_count,
            "limit": limit,
            "offset": offset,
        }

    async def account(self, name: str) -> int:
        """
        Given an account name, return an account id. Creates an account
        if it doesn't exist.

        When creating an account:
        - If the account name matches an existing username, the account is
          assigned to that user
        - Otherwise (e.g., __bank__), the account is assigned to the calling user

        Permission logic:
        - BankAccountsCreate: Can create any account (admin)
        - BankAccountsCreateAsUser: Can create accounts owned by self (user)
        """
        stmt = select(BankAccount.id).where(BankAccount.name == name)
        acc_id = await self._session.scalar(stmt)
        if acc_id is not None:
            return acc_id

        # Try admin permission first, then user permission
        can_create_any = False
        try:
            await authorize_database_session(
                self._session, PermissionCode.BankAccountsCreate
            )
            can_create_any = True
        except PermissionError:
            pass

        if not can_create_any:
            await authorize_database_session(
                self._session, PermissionCode.BankAccountsCreateAsUser
            )

        # Look up the user by username to assign correct ownership
        user_stmt = select(User.id).where(User.username == name)
        target_user_id = await self._session.scalar(user_stmt)

        # Determine the owner of the account
        if target_user_id is not None:
            # Account name matches a username - assign to that user
            user_id = target_user_id
        else:
            # System account (like __bank__) - assign to calling user or default to 1
            user_id = 1
            if hasattr(self._session, "__user_id"):
                user_id = getattr(self._session, "__user_id")

        # Create new account with next ID
        stmt_max = select(func.max(BankAccount.id))
        max_id = await self._session.scalar(stmt_max) or 0
        new_id = max_id + 1
        acc = BankAccount(id=new_id, user_id=user_id, name=name, enabled=True)
        self._session.add(acc)
        await self._session.commit()
        return new_id

    async def get_bank_account_id(self) -> int:
        """
        Get or create the special __bank__ account that holds negative balances
        representing the total currency issued into the system.
        """
        return await self.account("__bank__")

    async def currency_details(self, currency_symbol: str) -> dict:
        """
        Get detailed information about a currency including:
        - symbol, description, id
        - bank_balance: the __bank__ account's balance (negative = issued currency)
        - max_issuance: the negative limit for __bank__ (how much can be issued)
        - total_issued: absolute value of bank_balance (positive number of currency in circulation)
        """
        await authorize_database_session(
            self._session, PermissionCode.BankCurrencyGetDetails
        )

        # Get currency info
        stmt = select(Currency).where(Currency.symbol == currency_symbol)
        res = await self._session.exec(stmt)
        cur = res.first()
        if not cur:
            raise BankError(
                ErrorCode.BankAccountInvalidCurrency,
                f"Currency '{currency_symbol}' not found",
            )

        # Get __bank__ account and its balance/limit for this currency
        bank_account_id = await self.get_bank_account_id()
        bank_balance = await self._get_balance(bank_account_id, currency_symbol)

        # Get the negative limit (max issuance)
        currency_id = await self._get_currency_id_by_symbol(currency_symbol)
        stmt = select(BankAccountCurrency).where(
            BankAccountCurrency.account_id == bank_account_id,
            BankAccountCurrency.currency_id == currency_id,
        )
        res = await self._session.exec(stmt)
        bac = res.first()

        max_issuance = Decimal("0")
        allow_negative = False
        if bac:
            max_issuance = bac.negative_limit
            allow_negative = bac.allow_negative

        return {
            "id": cur.id,
            "symbol": cur.symbol,
            "description": cur.description,
            "user_id": cur.user_id,
            "bank_balance": bank_balance,
            "max_issuance": max_issuance,
            "total_issued": abs(bank_balance) if bank_balance < 0 else Decimal("0"),
            "allow_issuance": allow_negative,
            "decimal_precision": cur.decimal_precision,
        }

    async def currencies_details(self) -> List[dict]:
        """
        Get detailed information about all currencies.
        """
        await authorize_database_session(
            self._session, PermissionCode.BankCurrencyGetDetails
        )

        symbols = await self.currencies()
        result = []
        for symbol in symbols:
            # Use internal method to avoid repeated permission check
            details = await self._currency_details_internal(symbol)
            result.append(details)
        return result

    async def _currency_details_internal(self, currency_symbol: str) -> dict:
        """Internal method without permission check for batch operations."""
        # Get currency info
        stmt = select(Currency).where(Currency.symbol == currency_symbol)
        res = await self._session.exec(stmt)
        cur = res.first()
        if not cur:
            raise BankError(
                ErrorCode.BankAccountInvalidCurrency,
                f"Currency '{currency_symbol}' not found",
            )

        # Get __bank__ account and its balance/limit for this currency
        bank_account_id = await self.get_bank_account_id()
        bank_balance = await self._get_balance(bank_account_id, currency_symbol)

        # Get the negative limit (max issuance)
        currency_id = await self._get_currency_id_by_symbol(currency_symbol)
        stmt = select(BankAccountCurrency).where(
            BankAccountCurrency.account_id == bank_account_id,
            BankAccountCurrency.currency_id == currency_id,
        )
        res = await self._session.exec(stmt)
        bac = res.first()

        max_issuance = Decimal("0")
        allow_negative = False
        if bac:
            max_issuance = bac.negative_limit
            allow_negative = bac.allow_negative

        return {
            "id": cur.id,
            "symbol": cur.symbol,
            "description": cur.description,
            "user_id": cur.user_id,
            "bank_balance": str(bank_balance),
            "max_issuance": str(max_issuance),
            "total_issued": str(abs(bank_balance)) if bank_balance < 0 else "0",
            "allow_issuance": allow_negative,
            "decimal_precision": cur.decimal_precision,
        }

    async def set_currency_max_issuance(
        self, currency_symbol: str, max_issuance: Decimal
    ):
        """
        Set the maximum amount of currency that can be issued.
        This sets the negative limit on the __bank__ account for this currency.
        """
        await authorize_database_session(
            self._session, PermissionCode.BankCurrencySetMaxIssuance
        )

        if max_issuance < 0:
            raise BankError(
                ErrorCode.BankAccountNegativeInvalidLimit,
                "Max issuance must be non-negative",
            )

        bank_account_id = await self.get_bank_account_id()
        await self.allow_negative(bank_account_id, currency_symbol, True, max_issuance)

    async def create_currency(
        self,
        symbol: str,
        description: str = "",
        max_issuance: Decimal = Decimal("0"),
        decimal_precision: int = 8,
    ):
        """
        Create a new currency and optionally set its max issuance.

        Symbol must be:
        - Uppercase letters and numbers only (A-Z, 0-9)
        - No spaces or special characters
        - Maximum 32 characters

        Args:
            symbol: Currency symbol (e.g., "BTC", "USD")
            description: Currency description
            max_issuance: Maximum amount that can be issued
            decimal_precision: Number of decimal places to display (0-18, default 8)
        """
        await authorize_database_session(
            self._session, PermissionCode.BankCurrencyCreate
        )

        # Validate currency symbol
        if not symbol:
            raise BankError(
                ErrorCode.BankAccountInvalidCurrency, "Currency symbol cannot be empty"
            )
        if len(symbol) > 32:
            raise BankError(
                ErrorCode.BankAccountInvalidCurrency,
                "Currency symbol cannot be longer than 32 characters",
            )
        if not re.match(r"^[A-Z0-9]+$", symbol):
            raise BankError(
                ErrorCode.BankAccountInvalidCurrency,
                "Currency symbol must be uppercase letters and numbers only (no spaces or special characters)",
            )

        # Validate decimal_precision
        if decimal_precision < 0 or decimal_precision > 18:
            raise BankError(
                ErrorCode.BankAccountInvalidAmount,
                "Decimal precision must be between 0 and 18",
            )

        # Validate max_issuance
        if max_issuance <= 0:
            raise BankError(
                ErrorCode.BankAccountInvalidAmount,
                "Max issuance must be greater than zero",
            )

        # Check if currency already exists
        stmt = select(Currency).where(Currency.symbol == symbol)
        res = await self._session.exec(stmt)
        if res.first():
            raise BankError(
                ErrorCode.BankAccountInvalidCurrency,
                f"Currency '{symbol}' already exists",
            )

        user_id = 1
        if hasattr(self._session, "__user_id"):
            user_id = getattr(self._session, "__user_id")

        cur = Currency(
            symbol=symbol,
            description=description,
            user_id=user_id,
            decimal_precision=decimal_precision,
        )
        self._session.add(cur)
        await self._session.commit()
        await self._session.refresh(cur)

        # Set up __bank__ account for this currency with max_issuance limit
        bank_account_id = await self.get_bank_account_id()
        await self.allow_negative(bank_account_id, symbol, True, max_issuance)

        return cur

    async def set_currency_decimal_precision(
        self, currency_symbol: str, decimal_precision: int
    ):
        """
        Set the decimal precision for displaying a currency.

        Args:
            currency_symbol: The currency symbol
            decimal_precision: Number of decimal places to display (0-18)
        """
        await authorize_database_session(
            self._session, PermissionCode.BankCurrencySetMaxIssuance
        )  # Reuse this permission for now

        if decimal_precision < 0 or decimal_precision > 18:
            raise BankError(
                ErrorCode.BankAccountInvalidAmount,
                "Decimal precision must be between 0 and 18",
            )

        stmt = select(Currency).where(Currency.symbol == currency_symbol)
        res = await self._session.exec(stmt)
        cur = res.first()
        if not cur:
            raise BankError(
                ErrorCode.BankAccountInvalidCurrency,
                f"Currency '{currency_symbol}' not found",
            )

        cur.decimal_precision = decimal_precision
        self._session.add(cur)
        await self._session.commit()
