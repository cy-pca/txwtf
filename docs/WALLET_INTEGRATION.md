# TX.WTF Cryptocurrency Wallet Integration

## Technical Specification Document

**Version:** 1.1  
**Date:** January 28, 2026  
**Status:** Mostly Implemented (22/33 complete, 11 partial — see todo list)

---

## Table of Contents

1. [Executive Summary](#executive-summary)
2. [Current System Architecture](#current-system-architecture)
3. [Requirements](#requirements)
4. [Design Overview](#design-overview)
5. [Database Schema](#database-schema)
6. [Email Integration](#email-integration)
7. [Wallet RPC Integration](#wallet-rpc-integration)
8. [Deposit Flow](#deposit-flow)
9. [Withdrawal Flow](#withdrawal-flow)
10. [Fee Calculation](#fee-calculation)
11. [Hot Wallet Management](#hot-wallet-management)
12. [Security Considerations](#security-considerations)
13. [API Endpoints](#api-endpoints)
14. [Frontend Components](#frontend-components)
15. [Background Jobs](#background-jobs)
16. [Permissions](#permissions)
17. [Configuration](#configuration)
18. [Testing Strategy](#testing-strategy)
19. [Implementation Todo List](#implementation-todo-list)

---

## Executive Summary

This document specifies the integration of external cryptocurrency wallets (BTC, LTC, DOGE) with the TX.WTF banking system. The integration enables users to:

- Deposit cryptocurrency and receive corresponding internal currency
- Withdraw internal currency to external wallet addresses
- Optionally require email 2FA for withdrawal security

The implementation uses direct RPC communication with Bitcoin-style wallet daemons, with dynamic fee estimation and configurable approval thresholds.

---

## Current System Architecture

### Banking Model

TX.WTF uses a **double-entry ledger** system where:

- **Currency Issuance**: Transfer FROM `__bank__` (goes negative) TO user account
- **Currency Destruction**: Transfer FROM user account TO `__bank__` (reduces negative balance)
- **Zero-Sum Invariant**: Sum of all balances including `__bank__` equals zero

### Key Components

| Component | Location | Purpose |
|-----------|----------|---------|
| `Bank` class | `txwtf/core/bank.py` | Core banking operations |
| `Currency` model | `txwtf/core/model.py` | Currency definitions |
| `LedgerEntry` model | `txwtf/core/model.py` | Transaction records |
| `BankAccountCurrency` | `txwtf/core/model.py` | Per-account currency settings |
| Permission system | `txwtf/core/codes.py` | Fine-grained access control |
| Notification system | `txwtf/core/notification.py` | User notifications |
| Background jobs | `txwtf/core/jobs.py` | Periodic task execution |

---

## Requirements

### Functional Requirements

#### Deposits
- FR-D1: Generate unique deposit addresses per user per currency
- FR-D2: Monitor blockchain for incoming transactions
- FR-D3: Wait for configurable confirmation count before crediting
- FR-D4: Issue internal currency by transferring from `__bank__` to user
- FR-D5: Notify user of deposit detection and confirmation
- FR-D6: Track deposit history with transaction hashes

#### Withdrawals
- FR-W1: Validate destination address format per currency
- FR-W2: Check user balance before processing
- FR-W3: Support user-configurable auto-approval threshold
- FR-W4: Support system-wide maximum auto-approval threshold (admin-set)
- FR-W5: Support optional email 2FA confirmation
- FR-W6: Calculate network fee dynamically with user override option
- FR-W7: Burn internal currency by transferring to `__bank__`
- FR-W8: Broadcast transaction to network
- FR-W9: Track withdrawal status and confirmations
- FR-W10: Notify user of withdrawal status changes

#### Email Integration
- FR-E1: Send verification emails with unique codes
- FR-E2: Verify email by user entering code in UI
- FR-E3: Require verified email for withdrawal 2FA
- FR-E4: Send 2FA codes for withdrawal confirmation
- FR-E5: Send notification emails for deposits/withdrawals (optional)
- FR-E6: Allow user to enable/disable email notifications

#### Hot Wallet Management (Admin)
- FR-H1: Load/unload wallet files via frontend
- FR-H2: Export wallet to file (backup)
- FR-H3: Import wallet from file
- FR-H4: View wallet status (balance, connection, sync status)
- FR-H5: Configure RPC connection per currency

### Non-Functional Requirements

- NFR-1: Withdrawal processing latency < 30 seconds (after approval)
- NFR-2: Deposit detection latency < 60 seconds after mempool appearance
- NFR-3: Support at least 1000 active deposit addresses per currency
- NFR-4: All sensitive operations logged with full audit trail
- NFR-5: Email delivery within 30 seconds

---

## Design Overview

### Architecture Diagram

```
┌─────────────────────────────────────────────────────────────────────────┐
│                              Frontend                                    │
│  ┌─────────────┐  ┌──────────────┐  ┌──────────────┐  ┌─────────────┐  │
│  │   Deposit   │  │  Withdrawal  │  │   Wallet     │  │   Email     │  │
│  │    Modal    │  │    Modal     │  │   Admin      │  │  Verify     │  │
│  └─────────────┘  └──────────────┘  └──────────────┘  └─────────────┘  │
└─────────────────────────────────────────────────────────────────────────┘
                                    │
                                    ▼ HTTP/REST + WebSocket
┌─────────────────────────────────────────────────────────────────────────┐
│                              API Layer                                   │
│  ┌─────────────┐  ┌──────────────┐  ┌──────────────┐  ┌─────────────┐  │
│  │   Wallet    │  │    Email     │  │  Verification│  │   Admin     │  │
│  │   Router    │  │   Router     │  │    Router    │  │   Router    │  │
│  └─────────────┘  └──────────────┘  └──────────────┘  └─────────────┘  │
└─────────────────────────────────────────────────────────────────────────┘
                                    │
                                    ▼
┌─────────────────────────────────────────────────────────────────────────┐
│                              Core Layer                                  │
│  ┌─────────────────────────────────────────────────────────────────┐   │
│  │                      Wallet Service                              │   │
│  │  ┌─────────────┐  ┌──────────────┐  ┌──────────────────────┐   │   │
│  │  │  Deposit    │  │  Withdrawal  │  │  Hot Wallet Manager  │   │   │
│  │  │  Handler    │  │   Handler    │  │                      │   │   │
│  │  └─────────────┘  └──────────────┘  └──────────────────────┘   │   │
│  └─────────────────────────────────────────────────────────────────┘   │
│                                                                         │
│  ┌─────────────────────────────────────────────────────────────────┐   │
│  │                      Email Service                               │   │
│  │  ┌─────────────┐  ┌──────────────┐  ┌──────────────────────┐   │   │
│  │  │ Verification│  │     2FA      │  │    Notifications     │   │   │
│  │  │   Handler   │  │   Handler    │  │      Handler         │   │   │
│  │  └─────────────┘  └──────────────┘  └──────────────────────┘   │   │
│  └─────────────────────────────────────────────────────────────────┘   │
│                                                                         │
│  ┌─────────────────┐  ┌────────────────┐  ┌──────────────────────┐    │
│  │      Bank       │  │  Notification  │  │   Background Jobs    │    │
│  │    (existing)   │  │   (existing)   │  │     (extended)       │    │
│  └─────────────────┘  └────────────────┘  └──────────────────────┘    │
└─────────────────────────────────────────────────────────────────────────┘
                                    │
                                    ▼
┌─────────────────────────────────────────────────────────────────────────┐
│                          External Services                               │
│  ┌─────────────┐  ┌──────────────┐  ┌──────────────┐  ┌─────────────┐  │
│  │ Bitcoin RPC │  │ Litecoin RPC │  │ Dogecoin RPC │  │ SMTP Server │  │
│  │   (bitcoind)│  │  (litecoind) │  │  (dogecoind) │  │             │  │
│  └─────────────┘  └──────────────┘  └──────────────┘  └─────────────┘  │
└─────────────────────────────────────────────────────────────────────────┘
```

---

## Database Schema

### New Models

```python
# txwtf/core/model.py additions

class WalletType(str, PyEnum):
    """Type of external wallet connection."""
    BITCOIN_RPC = "bitcoin_rpc"  # Bitcoin Core compatible (BTC, LTC, DOGE)


class DepositStatus(str, PyEnum):
    """Status of external deposit."""
    PENDING_CONFIRMATION = "pending_confirmation"  # Detected, awaiting confirmations
    CONFIRMED = "confirmed"                        # Required confirmations reached
    CREDITED = "credited"                          # Internal currency issued
    FAILED = "failed"                              # Processing error


class WithdrawalStatus(str, PyEnum):
    """Status of external withdrawal."""
    PENDING_APPROVAL = "pending_approval"    # Awaiting auto/manual approval
    PENDING_2FA = "pending_2fa"              # Awaiting email 2FA confirmation
    APPROVED = "approved"                    # Approved, ready for processing
    PROCESSING = "processing"                # Being broadcast to network
    BROADCAST = "broadcast"                  # Transaction broadcast
    CONFIRMED = "confirmed"                  # Required confirmations reached
    FAILED = "failed"                        # Processing error
    CANCELLED = "cancelled"                  # Cancelled by user or admin
    REJECTED = "rejected"                    # Rejected by admin


class EmailVerificationPurpose(str, PyEnum):
    """Purpose of email verification code."""
    EMAIL_VERIFY = "email_verify"            # Initial email verification
    WITHDRAWAL_2FA = "withdrawal_2fa"        # Withdrawal 2FA confirmation
    PASSWORD_RESET = "password_reset"        # Password reset (future)


class WalletConfig(SystemObject, table=True):
    """
    Configuration for external wallet RPC connections.
    One record per supported cryptocurrency.
    """
    currency_symbol: str = Field(sa_type=String(16), unique=True, index=True)
    wallet_type: WalletType = Field(default=WalletType.BITCOIN_RPC)
    
    # RPC connection settings
    rpc_host: str = Field(sa_type=String(256), default="127.0.0.1")
    rpc_port: int = Field(default=8332)
    rpc_user: str = Field(sa_type=String(256), default="")
    rpc_password: str = Field(sa_type=String(256), default="")  # Encrypted in production
    wallet_name: Optional[str] = Field(sa_type=String(256), default=None)  # For multi-wallet mode
    
    # Confirmation requirements
    required_confirmations: int = Field(default=6)
    
    # Fee settings
    default_fee_rate: Decimal = Field(default=Decimal("0.0001"), 
                                       sa_column=Column(DECIMAL(precision=28, scale=10)))
    min_fee_rate: Decimal = Field(default=Decimal("0.00001"),
                                   sa_column=Column(DECIMAL(precision=28, scale=10)))
    max_fee_rate: Decimal = Field(default=Decimal("0.01"),
                                   sa_column=Column(DECIMAL(precision=28, scale=10)))
    
    # Limits
    min_deposit: Decimal = Field(default=Decimal("0.0001"),
                                  sa_column=Column(DECIMAL(precision=28, scale=10)))
    min_withdrawal: Decimal = Field(default=Decimal("0.0001"),
                                     sa_column=Column(DECIMAL(precision=28, scale=10)))
    max_withdrawal: Decimal = Field(default=Decimal("0"),  # 0 = no limit
                                     sa_column=Column(DECIMAL(precision=28, scale=10)))
    
    # System-wide auto-approval threshold (admin-set maximum)
    # User threshold cannot exceed this
    system_auto_approve_threshold: Decimal = Field(default=Decimal("0.1"),
                                                    sa_column=Column(DECIMAL(precision=28, scale=10)))
    
    # Status
    enabled: bool = Field(default=False)
    hot_wallet_loaded: bool = Field(default=False)
    
    # Timestamps
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), server_default=func.now()))
    updated_at: datetime = Field(sa_column=Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now()))


class WalletEndpoint(SystemObject, table=True):
    """Per-currency RPC endpoint for redundancy and load balancing."""

    wallet_config_id: int = Field(foreign_key="walletconfig.id", index=True)
    label: Optional[str] = Field(sa_type=String(64), default=None)
    rpc_host: str = Field(sa_type=String(256), default="127.0.0.1")
    rpc_port: int = Field(default=8332)
    rpc_user: str = Field(sa_type=String(256), default="")
    rpc_password: str = Field(sa_type=String(256), default="")
    wallet_name: Optional[str] = Field(sa_type=String(256), default=None)

    # Routing hints
    priority: int = Field(default=0, description="Lower number = preferred")
    weight: int = Field(default=1)
    healthy: bool = Field(default=True)
    disabled: bool = Field(default=False)
    fail_count: int = Field(default=0)
    cooldown_expires_at: Optional[datetime] = Field(default=None)
    last_error: Optional[str] = Field(sa_type=String(512), default=None)

    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), server_default=func.now()))
    updated_at: datetime = Field(sa_column=Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now()))


class DepositAddress(SystemObject, table=True):
    """
    Generated deposit addresses for users.
    Each user can have multiple addresses per currency.
    """
    __table_args__ = (
        UniqueConstraint('address', name='uix_deposit_address'),
    )
    
    user_id: int = Field(foreign_key="user.id", index=True)
    currency_symbol: str = Field(sa_type=String(16), index=True)
    address: str = Field(sa_type=String(256), index=True)
    
    # Address derivation info (for HD wallets)
    derivation_path: Optional[str] = Field(sa_type=String(64), default=None)
    address_index: Optional[int] = Field(default=None)
    
    # Lifecycle
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), server_default=func.now()))
    last_checked_at: Optional[datetime] = Field(default=None)
    expires_at: Optional[datetime] = Field(default=None)  # Optional address expiration
    
    # Status
    active: bool = Field(default=True)  # Can receive new deposits
    archived: bool = Field(default=False)  # No longer monitored (all deposits complete)


class ExternalDeposit(SystemObject, table=True):
    """
    Track incoming deposits from external wallets.
    """
    __table_args__ = (
        UniqueConstraint('tx_hash', 'vout_index', name='uix_deposit_txid_vout'),
    )
    
    user_id: int = Field(foreign_key="user.id", index=True)
    deposit_address_id: int = Field(foreign_key="depositaddress.id", index=True)
    currency_symbol: str = Field(sa_type=String(16), index=True)
    
    # Transaction details
    tx_hash: str = Field(sa_type=String(128), index=True)
    vout_index: int = Field(default=0)  # Output index for this deposit
    amount: Decimal = Field(sa_column=Column(DECIMAL(precision=28, scale=10)))
    
    # Confirmation tracking
    confirmations: int = Field(default=0)
    required_confirmations: int = Field(default=6)
    block_hash: Optional[str] = Field(sa_type=String(128), default=None)
    block_height: Optional[int] = Field(default=None)
    
    # Processing status
    status: DepositStatus = Field(default=DepositStatus.PENDING_CONFIRMATION, index=True)
    
    # Internal crediting
    credited_ledger_entry_id: Optional[int] = Field(foreign_key="ledgerentry.id", default=None)
    credited_account_id: Optional[int] = Field(foreign_key="bankaccount.id", default=None)
    
    # Timestamps
    detected_at: datetime = Field(sa_column=Column(DateTime(timezone=True), server_default=func.now()))
    confirmed_at: Optional[datetime] = Field(default=None)
    credited_at: Optional[datetime] = Field(default=None)
    
    # Error tracking
    error_message: Optional[str] = Field(sa_type=String(1024), default=None)


class ExternalWithdrawal(SystemObject, table=True):
    """
    Track outgoing withdrawals to external wallets.
    """
    user_id: int = Field(foreign_key="user.id", index=True)
    account_id: int = Field(foreign_key="bankaccount.id", index=True)
    currency_symbol: str = Field(sa_type=String(16), index=True)
    
    # Destination
    to_address: str = Field(sa_type=String(256))
    
    # Amounts
    amount: Decimal = Field(sa_column=Column(DECIMAL(precision=28, scale=10)))  # User-requested amount
    network_fee: Decimal = Field(sa_column=Column(DECIMAL(precision=28, scale=10)))  # Actual network fee
    total_deducted: Decimal = Field(sa_column=Column(DECIMAL(precision=28, scale=10)))  # amount + fee
    
    # Fee calculation details
    estimated_fee_rate: Decimal = Field(default=Decimal("0"), 
                                         sa_column=Column(DECIMAL(precision=28, scale=10)))
    user_fee_override: Optional[Decimal] = Field(default=None,
                                                  sa_column=Column(DECIMAL(precision=28, scale=10)))
    
    # Processing status
    status: WithdrawalStatus = Field(default=WithdrawalStatus.PENDING_APPROVAL, index=True)
    
    # Approval tracking
    auto_approved: bool = Field(default=False)
    approved_by_user_id: Optional[int] = Field(foreign_key="user.id", default=None)
    
    # 2FA tracking
    requires_2fa: bool = Field(default=False)
    twofa_verified: bool = Field(default=False)
    twofa_code_id: Optional[int] = Field(foreign_key="emailverification.id", default=None)
    
    # Transaction details (after broadcast)
    tx_hash: Optional[str] = Field(sa_type=String(128), index=True, default=None)
    confirmations: int = Field(default=0)
    block_hash: Optional[str] = Field(sa_type=String(128), default=None)
    block_height: Optional[int] = Field(default=None)
    
    # Internal debiting
    debit_ledger_entry_id: Optional[int] = Field(foreign_key="ledgerentry.id", default=None)
    
    # Timestamps
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), server_default=func.now()))
    approved_at: Optional[datetime] = Field(default=None)
    broadcast_at: Optional[datetime] = Field(default=None)
    confirmed_at: Optional[datetime] = Field(default=None)
    cancelled_at: Optional[datetime] = Field(default=None)
    
    # Error tracking
    error_message: Optional[str] = Field(sa_type=String(1024), default=None)
    retry_count: int = Field(default=0)


class UserWalletSettings(SystemObject, table=True):
    """
    Per-user wallet settings including auto-approval thresholds.
    """
    __table_args__ = (
        UniqueConstraint('user_id', 'currency_symbol', name='uix_user_wallet_settings'),
    )
    
    user_id: int = Field(foreign_key="user.id", index=True)
    currency_symbol: str = Field(sa_type=String(16))
    
    # User's auto-approval threshold (must be <= system threshold)
    auto_approve_threshold: Decimal = Field(default=Decimal("0"),
                                             sa_column=Column(DECIMAL(precision=28, scale=10)))
    
    # 2FA settings
    require_2fa_for_withdrawals: bool = Field(default=False)
    
    # Notification preferences
    email_on_deposit_detected: bool = Field(default=True)
    email_on_deposit_confirmed: bool = Field(default=True)
    email_on_withdrawal_approved: bool = Field(default=True)
    email_on_withdrawal_confirmed: bool = Field(default=True)
    
    # Default destination address (optional convenience)
    default_withdrawal_address: Optional[str] = Field(sa_type=String(256), default=None)


class EmailVerification(SystemObject, table=True):
    """
    Email verification codes for various purposes.
    """
    user_id: int = Field(foreign_key="user.id", index=True)
    email: str = Field(sa_type=String(256))  # Email address this code was sent to
    purpose: EmailVerificationPurpose = Field(index=True)
    
    # Code details
    code: str = Field(sa_type=String(32))  # The verification code
    code_hash: str = Field(sa_type=String(128))  # Hashed code for security
    
    # Related object (for 2FA linking)
    related_id: Optional[int] = Field(default=None)  # e.g., withdrawal_id
    related_type: Optional[str] = Field(sa_type=String(64), default=None)  # e.g., "withdrawal"
    
    # Lifecycle
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), server_default=func.now()))
    expires_at: datetime = Field(sa_column=Column(DateTime(timezone=True)))
    
    # Usage tracking
    attempts: int = Field(default=0)  # Number of verification attempts
    max_attempts: int = Field(default=5)
    verified: bool = Field(default=False)
    verified_at: Optional[datetime] = Field(default=None)
    
    # Security
    ip_address: Optional[str] = Field(sa_type=String(64), default=None)


class EmailConfig(SystemObject, table=True):
    """
    SMTP configuration for sending emails.
    Stored in database for admin configurability.
    """
    # SMTP settings
    smtp_host: str = Field(sa_type=String(256), default="localhost")
    smtp_port: int = Field(default=587)
    smtp_user: Optional[str] = Field(sa_type=String(256), default=None)
    smtp_password: Optional[str] = Field(sa_type=String(256), default=None)  # Encrypted
    smtp_use_tls: bool = Field(default=True)
    smtp_use_ssl: bool = Field(default=False)
    
    # Sender settings
    from_email: str = Field(sa_type=String(256), default="noreply@tx.wtf")
    from_name: str = Field(sa_type=String(256), default="TX.WTF")
    reply_to_email: Optional[str] = Field(sa_type=String(256), default=None)
    
    # Rate limiting
    max_emails_per_minute: int = Field(default=60)
    max_emails_per_user_per_hour: int = Field(default=10)
    
    # Verification settings
    verification_code_length: int = Field(default=6)
    verification_code_expiry_minutes: int = Field(default=15)
    
    # Feature flags
    email_enabled: bool = Field(default=False)
    verification_required_for_withdrawals: bool = Field(default=False)
    
    # Timestamps
    updated_at: datetime = Field(sa_column=Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now()))
```

### Migration Notes

1. Create new Alembic migration for all new tables
2. Initialize `WalletConfig` records for BTC, LTC, DOGE with disabled status
3. Create default `EmailConfig` record

---

## Email Integration

### Email Service (`txwtf/core/email.py`)

```python
"""
Email service for TX.WTF.

Handles:
- Email verification codes
- 2FA for withdrawals
- Notification emails
- SMTP configuration and sending
"""

import asyncio
import secrets
import hashlib
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional, Tuple
import logging

import aiosmtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from txwtf.core.model import (
    User, EmailVerification, EmailConfig, EmailVerificationPurpose
)
from txwtf.core.errors import EmailError
from txwtf.core.codes import ErrorCode


logger = logging.getLogger(__name__)


class EmailService:
    """Service for sending emails and managing verification codes."""
    
    def __init__(self, session: AsyncSession):
        self._session = session
        self._config: Optional[EmailConfig] = None
    
    async def _get_config(self) -> EmailConfig:
        """Get or create email configuration."""
        if self._config:
            return self._config
        
        stmt = select(EmailConfig).limit(1)
        result = await self._session.exec(stmt)
        config = result.first()
        
        if not config:
            config = EmailConfig()
            self._session.add(config)
            await self._session.commit()
            await self._session.refresh(config)
        
        self._config = config
        return config
    
    def _generate_code(self, length: int = 6) -> str:
        """Generate a secure numeric verification code."""
        return ''.join(secrets.choice('0123456789') for _ in range(length))
    
    def _hash_code(self, code: str) -> str:
        """Hash verification code for storage."""
        return hashlib.sha256(code.encode()).hexdigest()
    
    async def send_verification_email(
        self,
        user_id: int,
        purpose: EmailVerificationPurpose,
        related_id: Optional[int] = None,
        related_type: Optional[str] = None,
    ) -> Tuple[EmailVerification, str]:
        """
        Generate and send a verification code email.
        
        Returns:
            Tuple of (EmailVerification record, plain code)
        """
        config = await self._get_config()
        
        if not config.email_enabled:
            raise EmailError(ErrorCode.GenericError, "Email is not enabled")
        
        # Get user
        user = await self._session.get(User, user_id)
        if not user:
            raise EmailError(ErrorCode.UserDoesNotExist, "User not found")
        
        # Generate code
        code = self._generate_code(config.verification_code_length)
        code_hash = self._hash_code(code)
        
        # Create verification record
        expires_at = datetime.now(timezone.utc) + timedelta(
            minutes=config.verification_code_expiry_minutes
        )
        
        verification = EmailVerification(
            user_id=user_id,
            email=user.email,
            purpose=purpose,
            code=code[:3] + "***",  # Partial code for logging
            code_hash=code_hash,
            related_id=related_id,
            related_type=related_type,
            expires_at=expires_at,
        )
        self._session.add(verification)
        await self._session.commit()
        await self._session.refresh(verification)
        
        # Prepare email content
        subject, body = self._prepare_verification_email(
            user, purpose, code, related_type
        )
        
        # Send email
        await self._send_email(user.email, subject, body, config)
        
        return verification, code
    
    async def verify_code(
        self,
        user_id: int,
        code: str,
        purpose: EmailVerificationPurpose,
        related_id: Optional[int] = None,
    ) -> bool:
        """
        Verify a code entered by user.
        
        Returns True if valid, raises exception otherwise.
        """
        code_hash = self._hash_code(code)
        
        # Find matching verification record
        stmt = select(EmailVerification).where(
            EmailVerification.user_id == user_id,
            EmailVerification.purpose == purpose,
            EmailVerification.code_hash == code_hash,
            EmailVerification.verified == False,
        )
        if related_id:
            stmt = stmt.where(EmailVerification.related_id == related_id)
        
        result = await self._session.exec(stmt)
        verification = result.first()
        
        if not verification:
            raise EmailError(ErrorCode.GenericError, "Invalid verification code")
        
        # Check expiry
        if datetime.now(timezone.utc) > verification.expires_at:
            raise EmailError(ErrorCode.GenericError, "Verification code expired")
        
        # Check attempts
        if verification.attempts >= verification.max_attempts:
            raise EmailError(ErrorCode.GenericError, "Maximum attempts exceeded")
        
        # Mark as verified
        verification.verified = True
        verification.verified_at = datetime.now(timezone.utc)
        self._session.add(verification)
        await self._session.commit()
        
        return True
    
    async def send_notification_email(
        self,
        user_id: int,
        subject: str,
        body: str,
    ) -> bool:
        """Send a notification email to user."""
        config = await self._get_config()
        
        if not config.email_enabled:
            return False
        
        user = await self._session.get(User, user_id)
        if not user or not user.email_verified:
            return False
        
        await self._send_email(user.email, subject, body, config)
        return True
    
    def _prepare_verification_email(
        self,
        user: User,
        purpose: EmailVerificationPurpose,
        code: str,
        related_type: Optional[str],
    ) -> Tuple[str, str]:
        """Prepare email subject and body based on purpose."""
        
        if purpose == EmailVerificationPurpose.EMAIL_VERIFY:
            subject = "TX.WTF - Verify Your Email"
            body = f"""
Hello {user.name or user.username},

Please verify your email address by entering the following code:

    {code}

This code expires in 15 minutes.

If you did not request this verification, please ignore this email.

- TX.WTF
"""
        elif purpose == EmailVerificationPurpose.WITHDRAWAL_2FA:
            subject = "TX.WTF - Withdrawal Confirmation Required"
            body = f"""
Hello {user.name or user.username},

A withdrawal has been requested from your account.

To confirm this withdrawal, please enter the following code:

    {code}

This code expires in 15 minutes.

If you did not request this withdrawal, DO NOT enter this code and 
immediately contact support.

- TX.WTF
"""
        else:
            subject = "TX.WTF - Verification Code"
            body = f"Your verification code is: {code}"
        
        return subject, body
    
    async def _send_email(
        self,
        to_email: str,
        subject: str,
        body: str,
        config: EmailConfig,
    ):
        """Send email via SMTP."""
        msg = MIMEMultipart()
        msg['From'] = f"{config.from_name} <{config.from_email}>"
        msg['To'] = to_email
        msg['Subject'] = subject
        
        if config.reply_to_email:
            msg['Reply-To'] = config.reply_to_email
        
        msg.attach(MIMEText(body, 'plain'))
        
        try:
            if config.smtp_use_ssl:
                await aiosmtplib.send(
                    msg,
                    hostname=config.smtp_host,
                    port=config.smtp_port,
                    username=config.smtp_user,
                    password=config.smtp_password,
                    use_tls=True,
                )
            else:
                await aiosmtplib.send(
                    msg,
                    hostname=config.smtp_host,
                    port=config.smtp_port,
                    username=config.smtp_user,
                    password=config.smtp_password,
                    start_tls=config.smtp_use_tls,
                )
        except Exception as e:
            logger.error(f"Failed to send email: {e}")
            raise EmailError(ErrorCode.GenericError, f"Failed to send email: {e}")
```

---

## Wallet RPC Integration

### RPC Client Base (`txwtf/core/wallet/rpc.py`)

```python
"""
Bitcoin-style RPC client for cryptocurrency wallet integration.

Supports Bitcoin Core, Litecoin Core, and Dogecoin Core.
"""

import asyncio
import json
import logging
from decimal import Decimal
from typing import Any, Dict, List, Optional
from dataclasses import dataclass

import aiohttp

from txwtf.core.errors import WalletError
from txwtf.core.codes import ErrorCode


logger = logging.getLogger(__name__)


@dataclass
class RPCConfig:
    """RPC connection configuration."""
    host: str = "127.0.0.1"
    port: int = 8332
    user: str = ""
    password: str = ""
    wallet_name: Optional[str] = None
    timeout: int = 30


class BitcoinRPC:
    """
    Async Bitcoin-style RPC client.
    
    Compatible with:
    - Bitcoin Core (bitcoind)
    - Litecoin Core (litecoind)
    - Dogecoin Core (dogecoind)
    """
    
    def __init__(self, config: RPCConfig):
        self.config = config
        self._session: Optional[aiohttp.ClientSession] = None
    
    @property
    def url(self) -> str:
        base = f"http://{self.config.host}:{self.config.port}"
        if self.config.wallet_name:
            return f"{base}/wallet/{self.config.wallet_name}"
        return base
    
    async def __aenter__(self):
        auth = aiohttp.BasicAuth(self.config.user, self.config.password)
        self._session = aiohttp.ClientSession(auth=auth)
        return self
    
    async def __aexit__(self, *args):
        if self._session:
            await self._session.close()
            self._session = None
    
    async def call(self, method: str, params: List[Any] = None) -> Any:
        """Make RPC call to daemon."""
        if not self._session:
            raise WalletError(ErrorCode.GenericError, "RPC session not initialized")
        
        payload = {
            "jsonrpc": "1.0",
            "id": "txwtf",
            "method": method,
            "params": params or [],
        }
        
        try:
            async with self._session.post(
                self.url,
                json=payload,
                timeout=aiohttp.ClientTimeout(total=self.config.timeout),
            ) as response:
                data = await response.json()
                
                if data.get("error"):
                    error = data["error"]
                    raise WalletError(
                        ErrorCode.GenericError,
                        f"RPC error {error.get('code')}: {error.get('message')}"
                    )
                
                return data.get("result")
        
        except aiohttp.ClientError as e:
            raise WalletError(ErrorCode.GenericError, f"RPC connection error: {e}")
    
    # ==========================================================================
    # Wallet Management
    # ==========================================================================
    
    async def get_wallet_info(self) -> Dict:
        """Get wallet information."""
        return await self.call("getwalletinfo")
    
    async def list_wallets(self) -> List[str]:
        """List loaded wallet names."""
        return await self.call("listwallets")
    
    async def load_wallet(self, wallet_name: str) -> Dict:
        """Load a wallet file."""
        return await self.call("loadwallet", [wallet_name])
    
    async def unload_wallet(self, wallet_name: str = None) -> Dict:
        """Unload a wallet."""
        params = [wallet_name] if wallet_name else []
        return await self.call("unloadwallet", params)
    
    async def create_wallet(
        self,
        wallet_name: str,
        disable_private_keys: bool = False,
        blank: bool = False,
        passphrase: str = "",
        avoid_reuse: bool = False,
    ) -> Dict:
        """Create a new wallet."""
        return await self.call("createwallet", [
            wallet_name,
            disable_private_keys,
            blank,
            passphrase,
            avoid_reuse,
        ])
    
    async def backup_wallet(self, destination: str) -> None:
        """Backup wallet to file."""
        await self.call("backupwallet", [destination])
    
    async def dump_wallet(self, filename: str) -> Dict:
        """Dump all wallet keys to file."""
        return await self.call("dumpwallet", [filename])
    
    async def import_wallet(self, filename: str) -> None:
        """Import wallet from dump file."""
        await self.call("importwallet", [filename])
    
    # ==========================================================================
    # Address Management
    # ==========================================================================
    
    async def get_new_address(self, label: str = "", address_type: str = None) -> str:
        """Generate a new receiving address."""
        params = [label]
        if address_type:
            params.append(address_type)
        return await self.call("getnewaddress", params)
    
    async def validate_address(self, address: str) -> Dict:
        """Validate a cryptocurrency address."""
        return await self.call("validateaddress", [address])
    
    async def list_received_by_address(
        self,
        min_conf: int = 1,
        include_empty: bool = False,
        include_watchonly: bool = False,
    ) -> List[Dict]:
        """List balances by receiving address."""
        return await self.call("listreceivedbyaddress", [
            min_conf, include_empty, include_watchonly
        ])
    
    # ==========================================================================
    # Transaction Management
    # ==========================================================================
    
    async def get_transaction(self, txid: str, include_watchonly: bool = False) -> Dict:
        """Get detailed information about a transaction."""
        return await self.call("gettransaction", [txid, include_watchonly])
    
    async def list_transactions(
        self,
        label: str = "*",
        count: int = 10,
        skip: int = 0,
        include_watchonly: bool = False,
    ) -> List[Dict]:
        """List recent transactions."""
        return await self.call("listtransactions", [
            label, count, skip, include_watchonly
        ])
    
    async def list_unspent(
        self,
        min_conf: int = 1,
        max_conf: int = 9999999,
        addresses: List[str] = None,
    ) -> List[Dict]:
        """List unspent transaction outputs."""
        return await self.call("listunspent", [
            min_conf, max_conf, addresses or []
        ])
    
    async def send_to_address(
        self,
        address: str,
        amount: Decimal,
        comment: str = "",
        comment_to: str = "",
        subtract_fee: bool = False,
    ) -> str:
        """Send cryptocurrency to an address. Returns transaction ID."""
        return await self.call("sendtoaddress", [
            address,
            float(amount),
            comment,
            comment_to,
            subtract_fee,
        ])
    
    async def send_many(
        self,
        amounts: Dict[str, Decimal],
        min_conf: int = 1,
        comment: str = "",
        subtract_fee_from: List[str] = None,
    ) -> str:
        """Send to multiple addresses. Returns transaction ID."""
        amounts_float = {addr: float(amt) for addr, amt in amounts.items()}
        return await self.call("sendmany", [
            "",  # fromaccount (deprecated)
            amounts_float,
            min_conf,
            comment,
            subtract_fee_from or [],
        ])
    
    # ==========================================================================
    # Fee Estimation
    # ==========================================================================
    
    async def estimate_smart_fee(
        self,
        conf_target: int = 6,
        estimate_mode: str = "ECONOMICAL",
    ) -> Dict:
        """
        Estimate fee rate for confirmation within conf_target blocks.
        
        Returns:
            {"feerate": Decimal, "blocks": int}
            feerate is in BTC/kB
        """
        result = await self.call("estimatesmartfee", [conf_target, estimate_mode])
        if "feerate" in result:
            result["feerate"] = Decimal(str(result["feerate"]))
        return result
    
    # ==========================================================================
    # Blockchain Info
    # ==========================================================================
    
    async def get_blockchain_info(self) -> Dict:
        """Get blockchain state information."""
        return await self.call("getblockchaininfo")
    
    async def get_block_count(self) -> int:
        """Get current block height."""
        return await self.call("getblockcount")
    
    async def get_balance(self, min_conf: int = 1) -> Decimal:
        """Get wallet balance."""
        result = await self.call("getbalance", ["*", min_conf])
        return Decimal(str(result))
    
    async def get_unconfirmed_balance(self) -> Decimal:
        """Get unconfirmed balance."""
        result = await self.call("getunconfirmedbalance")
        return Decimal(str(result))
```

---

### RPC Endpoint Redundancy & Balancing

TX.WTF handles resiliency by separating **policy** (stored on `WalletConfig`) from **connectivity** (stored on `WalletEndpoint`). Each currency can register multiple RPC endpoints that point at the same chain, which unlocks:

- Active/standby failover via the `priority` field (lower number wins)
- Biased load sharing within a priority tier via `weight`
- Graceful degradation by toggling `disabled`, `healthy`, or setting `cooldown_expires_at`
- Telemetry on repeated failures using `fail_count` + `last_error`

**Selection algorithm**

1. Query all endpoints for the currency where `disabled == False` and (no cooldown or cooldown expired).
2. Partition by the lowest priority value that still has eligible endpoints.
3. Sort that tier by `healthy` (healthy first), `-weight`, and `id` to produce a deterministic winner today. A later iteration will add weighted round-robin rotation, but the database schema already carries the needed hints.
4. If no eligible endpoints remain, the system falls back to the legacy single-endpoint fields on `WalletConfig` so existing deployments continue to work.

**Operational touchpoints**

- Wallet admin APIs will expose CRUD operations for endpoints (`/wallet/admin/endpoints/*`) plus health toggles.
- Background reconciliation jobs will be able to mark endpoints unhealthy after repeated RPC connection failures and automatically lift the cooldown once they recover.
- Observability hooks (Prometheus counters + structured logs) will emit per-endpoint success/failure counts so an on-call engineer can see when we hit a backup node.

Until the UI ships, administrators can seed endpoints directly through the API or alembic data migrations. The codebase now prefers endpoint records when opening any RPC session.

---

## Deposit Flow

### Deposit Handler (`txwtf/core/wallet/deposit.py`)

```python
"""
Deposit handling for external cryptocurrency wallets.

Flow:
1. User requests deposit address
2. System generates new address via RPC
3. Background job monitors for incoming transactions
4. Upon detection, create pending deposit record
5. Monitor for confirmations
6. Once confirmed, credit user's internal account
"""

async def get_or_create_deposit_address(
    session: AsyncSession,
    user_id: int,
    currency_symbol: str,
) -> DepositAddress:
    """
    Get existing or create new deposit address for user/currency.
    
    For now, generates one address per user per currency.
    Future: support multiple addresses, HD derivation.
    """
    # Check for existing active address
    stmt = select(DepositAddress).where(
        DepositAddress.user_id == user_id,
        DepositAddress.currency_symbol == currency_symbol,
        DepositAddress.active == True,
    )
    result = await session.exec(stmt)
    existing = result.first()
    
    if existing:
        return existing
    
    # Generate new address via RPC
    config = await get_wallet_config(session, currency_symbol)
    
    async with get_rpc_client(config) as rpc:
        label = f"user_{user_id}"
        address = await rpc.get_new_address(label)
    
    # Store address
    deposit_address = DepositAddress(
        user_id=user_id,
        currency_symbol=currency_symbol,
        address=address,
    )
    session.add(deposit_address)
    await session.commit()
    await session.refresh(deposit_address)
    
    return deposit_address


async def process_incoming_deposits(
    session: AsyncSession,
    currency_symbol: str,
):
    """
    Scan for new deposits and update confirmation counts.
    Called periodically by background job.
    """
    config = await get_wallet_config(session, currency_symbol)
    
    async with get_rpc_client(config) as rpc:
        # Get recent transactions
        transactions = await rpc.list_transactions("*", count=100)
        
        for tx in transactions:
            if tx.get("category") != "receive":
                continue
            
            await process_incoming_transaction(session, currency_symbol, tx, config)
        
        # Update confirmation counts for pending deposits
        await update_deposit_confirmations(session, currency_symbol, rpc)


async def credit_confirmed_deposit(
    session: AsyncSession,
    deposit: ExternalDeposit,
):
    """
    Credit user's internal account after deposit is confirmed.
    
    This transfers from __bank__ to user's account, effectively
    minting the internal currency representation.
    """
    bank = Bank(session)
    
    # Get user's default account
    user_accounts = await bank.accounts(current_user_only=False)
    # Find account for this user
    stmt = select(BankAccount).where(
        BankAccount.user_id == deposit.user_id
    ).limit(1)
    result = await session.exec(stmt)
    user_account = result.first()
    
    if not user_account:
        # Create account for user
        user_account_id = await bank.create_account_for_user_named(
            deposit.user_id,
            f"user{deposit.user_id}"
        )
    else:
        user_account_id = user_account.id
    
    # Get __bank__ account
    bank_account_id = await bank.get_bank_account_id()
    
    # Transfer from __bank__ to user (minting)
    await bank.transfer(
        bank_account_id,
        user_account_id,
        deposit.amount,
        deposit.currency_symbol,
    )
    
    # Update deposit status
    deposit.status = DepositStatus.CREDITED
    deposit.credited_at = datetime.now(timezone.utc)
    deposit.credited_account_id = user_account_id
    session.add(deposit)
    await session.commit()
    
    # Notify user
    await create_notification(
        session,
        deposit.user_id,
        NotificationType.DEPOSIT_CREDITED,
        f"Deposit of {deposit.amount} {deposit.currency_symbol} has been credited to your account",
        related_id=deposit.id,
        related_type="external_deposit",
    )
```

---

## Withdrawal Flow

### Withdrawal Handler (`txwtf/core/wallet/withdrawal.py`)

```python
"""
Withdrawal handling for external cryptocurrency wallets.

Flow:
1. User submits withdrawal request with address, amount, optional fee
2. Validate address format
3. Check balance
4. Calculate fee (dynamic or user-specified)
5. Check auto-approval thresholds
6. If requires 2FA, send email code and wait
7. If requires admin approval, queue for review
8. Debit user's internal account (burn currency)
9. Broadcast transaction to network
10. Monitor for confirmations
"""

async def create_withdrawal_request(
    session: AsyncSession,
    user_id: int,
    account_id: int,
    currency_symbol: str,
    to_address: str,
    amount: Decimal,
    user_fee_rate: Optional[Decimal] = None,
) -> ExternalWithdrawal:
    """
    Create a new withdrawal request.
    
    Validates address, checks balance, calculates fees,
    and determines approval requirements.
    """
    # Get wallet config
    config = await get_wallet_config(session, currency_symbol)
    
    if not config.enabled:
        raise WalletError(ErrorCode.GenericError, 
                         f"Withdrawals for {currency_symbol} are disabled")
    
    # Validate address
    async with get_rpc_client(config) as rpc:
        validation = await rpc.validate_address(to_address)
        if not validation.get("isvalid"):
            raise WalletError(ErrorCode.GenericError, "Invalid address format")
    
    # Check minimum
    if amount < config.min_withdrawal:
        raise WalletError(ErrorCode.GenericError,
                         f"Minimum withdrawal is {config.min_withdrawal} {currency_symbol}")
    
    # Check maximum
    if config.max_withdrawal > 0 and amount > config.max_withdrawal:
        raise WalletError(ErrorCode.GenericError,
                         f"Maximum withdrawal is {config.max_withdrawal} {currency_symbol}")
    
    # Calculate fee
    network_fee = await estimate_withdrawal_fee(session, currency_symbol, user_fee_rate)
    
    total_deducted = amount + network_fee
    
    # Check balance
    bank = Bank(session)
    balance = await bank.balance(account_id, currency_symbol)
    
    if balance < total_deducted:
        raise WalletError(ErrorCode.GenericError,
                         f"Insufficient balance. Need {total_deducted}, have {balance}")
    
    # Determine approval requirements
    user_settings = await get_user_wallet_settings(session, user_id, currency_symbol)
    
    requires_2fa = user_settings.require_2fa_for_withdrawals
    auto_approved = False
    
    # Check auto-approval threshold
    user_threshold = min(
        user_settings.auto_approve_threshold,
        config.system_auto_approve_threshold
    )
    
    if amount <= user_threshold:
        auto_approved = True
        initial_status = WithdrawalStatus.APPROVED
    elif requires_2fa:
        initial_status = WithdrawalStatus.PENDING_2FA
    else:
        initial_status = WithdrawalStatus.PENDING_APPROVAL
    
    # Create withdrawal record
    withdrawal = ExternalWithdrawal(
        user_id=user_id,
        account_id=account_id,
        currency_symbol=currency_symbol,
        to_address=to_address,
        amount=amount,
        network_fee=network_fee,
        total_deducted=total_deducted,
        estimated_fee_rate=network_fee,
        user_fee_override=user_fee_rate,
        status=initial_status,
        auto_approved=auto_approved,
        requires_2fa=requires_2fa,
    )
    
    if auto_approved:
        withdrawal.approved_at = datetime.now(timezone.utc)
    
    session.add(withdrawal)
    await session.commit()
    await session.refresh(withdrawal)
    
    # If requires 2FA, send email
    if requires_2fa and not auto_approved:
        email_service = EmailService(session)
        await email_service.send_verification_email(
            user_id,
            EmailVerificationPurpose.WITHDRAWAL_2FA,
            related_id=withdrawal.id,
            related_type="withdrawal",
        )
    
    return withdrawal


async def process_approved_withdrawal(
    session: AsyncSession,
    withdrawal: ExternalWithdrawal,
):
    """
    Process an approved withdrawal: debit account and broadcast tx.
    """
    bank = Bank(session)
    
    # Get __bank__ account
    bank_account_id = await bank.get_bank_account_id()
    
    # Transfer from user to __bank__ (burning currency)
    await bank.transfer(
        withdrawal.account_id,
        bank_account_id,
        withdrawal.total_deducted,
        withdrawal.currency_symbol,
    )
    
    # Get config and broadcast
    config = await get_wallet_config(session, withdrawal.currency_symbol)
    
    withdrawal.status = WithdrawalStatus.PROCESSING
    session.add(withdrawal)
    await session.commit()
    
    async with get_rpc_client(config) as rpc:
        try:
            tx_hash = await rpc.send_to_address(
                withdrawal.to_address,
                withdrawal.amount,
                comment=f"TX.WTF withdrawal {withdrawal.id}",
            )
            
            withdrawal.tx_hash = tx_hash
            withdrawal.status = WithdrawalStatus.BROADCAST
            withdrawal.broadcast_at = datetime.now(timezone.utc)
        except Exception as e:
            withdrawal.status = WithdrawalStatus.FAILED
            withdrawal.error_message = str(e)
            # TODO: Handle refund
    
    session.add(withdrawal)
    await session.commit()
```

---

## Fee Calculation

### Dynamic Fee Estimation

```python
async def estimate_withdrawal_fee(
    session: AsyncSession,
    currency_symbol: str,
    user_fee_rate: Optional[Decimal] = None,
) -> Decimal:
    """
    Estimate network fee for withdrawal.
    
    Uses RPC estimatesmartfee for dynamic estimation,
    with optional user override within bounds.
    """
    config = await get_wallet_config(session, currency_symbol)
    
    if user_fee_rate is not None:
        # User provided fee rate - validate bounds
        if user_fee_rate < config.min_fee_rate:
            raise WalletError(ErrorCode.GenericError,
                             f"Fee rate too low. Minimum is {config.min_fee_rate}")
        if user_fee_rate > config.max_fee_rate:
            raise WalletError(ErrorCode.GenericError,
                             f"Fee rate too high. Maximum is {config.max_fee_rate}")
        return user_fee_rate
    
    # Get dynamic estimate from network
    async with get_rpc_client(config) as rpc:
        try:
            estimate = await rpc.estimate_smart_fee(conf_target=6)
            fee_rate = estimate.get("feerate", config.default_fee_rate)
            
            # Convert from BTC/kB to absolute fee for typical tx size (~250 bytes)
            estimated_fee = fee_rate * Decimal("0.25")  # 250 bytes = 0.25 kB
            
            # Clamp to bounds
            return max(config.min_fee_rate, min(estimated_fee, config.max_fee_rate))
        
        except Exception:
            # Fallback to default
            return config.default_fee_rate
```

---

## Hot Wallet Management

### Admin Wallet Operations (`txwtf/core/wallet/admin.py`)

```python
"""
Administrative hot wallet management operations.

These operations require admin permissions and provide
control over wallet daemon state.
"""

Endpoint CRUD lives beside the existing wallet file actions. Admin operators can:

- List all configured endpoints per currency with health/priority metadata
- Create/update/delete endpoints via `/wallet/admin/endpoints/{currency}` and `/wallet/admin/endpoints/{endpoint_id}`
- Toggle `disabled`/`healthy` flags or force a cooldown window when maintenance is planned
- Promote/demote nodes by adjusting their priority/weight without restarting any service

The API transport matches the rest of the admin router so the UI can reuse the same permission gates.

async def get_wallet_status(
    session: AsyncSession,
    currency_symbol: str,
) -> Dict:
    """Get wallet connection and sync status."""
    config = await get_wallet_config(session, currency_symbol)
    
    status = {
        "currency_symbol": currency_symbol,
        "enabled": config.enabled,
        "connected": False,
        "synced": False,
        "block_height": 0,
        "balance": Decimal("0"),
        "unconfirmed_balance": Decimal("0"),
        "wallet_loaded": False,
        "wallet_name": config.wallet_name,
    }
    
    if not config.enabled:
        return status
    
    try:
        async with get_rpc_client(config) as rpc:
            status["connected"] = True
            
            # Get blockchain info
            chain_info = await rpc.get_blockchain_info()
            status["block_height"] = chain_info.get("blocks", 0)
            status["synced"] = chain_info.get("initialblockdownload", True) == False
            
            # Get wallet info
            try:
                wallet_info = await rpc.get_wallet_info()
                status["wallet_loaded"] = True
                status["balance"] = Decimal(str(wallet_info.get("balance", 0)))
                status["unconfirmed_balance"] = Decimal(str(
                    wallet_info.get("unconfirmed_balance", 0)
                ))
            except:
                status["wallet_loaded"] = False
    
    except Exception as e:
        status["error"] = str(e)
    
    return status


async def load_wallet_file(
    session: AsyncSession,
    currency_symbol: str,
    wallet_name: str,
) -> Dict:
    """Load a wallet file into the daemon."""
    await authorize_database_session(
        session, PermissionCode.WalletAdminLoadUnload
    )
    
    config = await get_wallet_config(session, currency_symbol)
    
    async with get_rpc_client(config) as rpc:
        result = await rpc.load_wallet(wallet_name)
        
        # Update config with new wallet name
        config.wallet_name = wallet_name
        config.hot_wallet_loaded = True
        session.add(config)
        await session.commit()
        
        return result


async def unload_wallet_file(
    session: AsyncSession,
    currency_symbol: str,
) -> Dict:
    """Unload the current wallet from daemon."""
    await authorize_database_session(
        session, PermissionCode.WalletAdminLoadUnload
    )
    
    config = await get_wallet_config(session, currency_symbol)
    
    async with get_rpc_client(config) as rpc:
        result = await rpc.unload_wallet(config.wallet_name)
        
        config.hot_wallet_loaded = False
        session.add(config)
        await session.commit()
        
        return result


async def backup_wallet(
    session: AsyncSession,
    currency_symbol: str,
    backup_path: str,
) -> None:
    """Create wallet backup to specified path."""
    await authorize_database_session(
        session, PermissionCode.WalletAdminExportImport
    )
    
    config = await get_wallet_config(session, currency_symbol)
    
    async with get_rpc_client(config) as rpc:
        await rpc.backup_wallet(backup_path)


async def export_wallet_keys(
    session: AsyncSession,
    currency_symbol: str,
    export_path: str,
) -> Dict:
    """Export all wallet keys to file (dumpwallet)."""
    await authorize_database_session(
        session, PermissionCode.WalletAdminExportImport
    )
    
    config = await get_wallet_config(session, currency_symbol)
    
    async with get_rpc_client(config) as rpc:
        return await rpc.dump_wallet(export_path)


async def import_wallet_keys(
    session: AsyncSession,
    currency_symbol: str,
    import_path: str,
) -> None:
    """Import wallet keys from file (importwallet)."""
    await authorize_database_session(
        session, PermissionCode.WalletAdminExportImport
    )
    
    config = await get_wallet_config(session, currency_symbol)
    
    async with get_rpc_client(config) as rpc:
        await rpc.import_wallet(import_path)
```

---

## Security Considerations

### Threat Model

| Threat | Mitigation |
|--------|------------|
| Stolen RPC credentials | Store encrypted, limit network access |
| Unauthorized withdrawals | 2FA, approval thresholds, permission system |
| Double-spend attacks | Wait for sufficient confirmations |
| Address reuse tracking | Generate unique addresses per deposit |
| Email code interception | Short expiry, rate limiting, HTTPS |
| Admin abuse | Audit logging, require multiple admins |
| Hot wallet theft | Keep minimal balance, cold storage for reserves |

### Key Security Features

1. **Tiered Approval System**
   - User-set auto-approval threshold
   - System-wide maximum threshold
   - Admin approval for large amounts

2. **Email 2FA**
   - Optional per-user setting
   - Time-limited codes (15 min default)
   - Rate limiting on code requests
   - Maximum attempt limits

3. **Permission Granularity**
   - Separate permissions for each operation
   - Admin vs user permission levels
   - Group-based permission delegation

4. **Audit Trail**
   - All wallet operations logged
   - Transaction hashes stored
   - Approval/rejection tracking

---

## API Endpoints

### Wallet Endpoints

```
# Deposit
GET  /wallet/deposit/address/{currency}    # Get deposit address
GET  /wallet/deposit/history               # User's deposit history
GET  /wallet/deposit/{id}                  # Deposit details

# Withdrawal
POST /wallet/withdrawal                    # Create withdrawal request
POST /wallet/withdrawal/{id}/cancel        # Cancel pending withdrawal
POST /wallet/withdrawal/{id}/verify-2fa    # Submit 2FA code
GET  /wallet/withdrawal/history            # User's withdrawal history
GET  /wallet/withdrawal/{id}               # Withdrawal details
GET  /wallet/withdrawal/fee-estimate       # Get fee estimate

# User Settings
GET  /wallet/settings                      # Get user's wallet settings
PUT  /wallet/settings                      # Update wallet settings

# Admin Endpoints
GET  /wallet/admin/status/{currency}       # Wallet connection status
POST /wallet/admin/load/{currency}         # Load wallet file
POST /wallet/admin/unload/{currency}       # Unload wallet file
POST /wallet/admin/backup/{currency}       # Backup wallet
POST /wallet/admin/export/{currency}       # Export wallet keys
POST /wallet/admin/import/{currency}       # Import wallet keys
GET  /wallet/admin/config/{currency}       # Get wallet config
PUT  /wallet/admin/config/{currency}       # Update wallet config
GET  /wallet/admin/endpoints/{currency}    # List RPC endpoints + health
POST /wallet/admin/endpoints/{currency}    # Create endpoint for currency
PUT  /wallet/admin/endpoints/{endpoint_id} # Update endpoint settings/health
DELETE /wallet/admin/endpoints/{endpoint_id} # Remove endpoint
POST /wallet/admin/endpoints/{endpoint_id}/toggle # Quick enable/disable
GET  /wallet/admin/pending-withdrawals     # List pending approvals
POST /wallet/admin/approve/{id}            # Approve withdrawal
POST /wallet/admin/reject/{id}             # Reject withdrawal
GET  /wallet/admin/jobs/status             # Wallet job/queue metrics
```

### Email Endpoints

```
# Verification
POST /email/send-verification              # Send email verification code
POST /email/verify                         # Verify email with code

# Admin
GET  /email/config                         # Get email config
PUT  /email/config                         # Update email config
POST /email/test                           # Send test email
```

---

## Frontend Components

### Deposit Modal

- Currency selector
- Display deposit address with QR code
- Copy address button
- Show pending deposits with confirmation progress
- Deposit history table

### Withdrawal Modal

- Currency selector
- Address input with validation indicator
- Amount input with max balance button
- Fee estimate display
- Custom fee input (advanced)
- 2FA code input (when required)
- Submit/cancel buttons
- Pending withdrawal status

### Wallet Settings (User)

- Per-currency settings panel
- Auto-approval threshold slider (0 to system max)
- 2FA toggle for withdrawals
- Notification preferences
- Default withdrawal address (optional)

### Wallet Admin Panel

- Wallet status dashboard (per currency)
- Connection status indicators
- Balance displays
- Load/unload wallet controls
- Export/import wallet buttons
- Pending withdrawal approval queue
- Configuration form (RPC, limits, fees)

### Email Settings (User)

- Email verification status
- Verify email button
- Notification preferences

### Email Admin Panel

- SMTP configuration form
- Test email button
- Rate limiting settings
- Feature toggles

---

## Background Jobs

### Wallet Job Manager (`txwtf/core/jobs.py`)

- `WalletJobManager` schedules deposit scans, confirmation refresh, withdrawal broadcasts, and email-code cleanup using per-task intervals (30s/60s/30s/5m defaults).
- Work is pushed onto a `ShardedWalletJobQueue`, which assigns one asyncio worker pool per currency so BTC/LTC/DOGE cannot starve each other.
- Each queue shard enforces backpressure (bounded `max_queue_size`), tracks metrics (`enqueued`, `completed`, `failed`), and exposes per-shard depth for alerting.
- Withdrawals are pulled in small batches with optional `FOR UPDATE SKIP LOCKED` when running on Postgres, enabling safe horizontal scaling of workers.

```python
from txwtf.core.jobs import ShardedWalletJobQueue, WalletJobManager

queue = ShardedWalletJobQueue(
    handler=worker_dispatch,
    workers_per_shard=2,
    max_queue_size=500,
)

manager = WalletJobManager(
    engine,
    interval_seconds=30,
    workers_per_currency=2,
    withdrawal_batch_size=25,
)

await queue.start()
await manager.start()
```

`WalletJobManager.wait_for_idle()` allows tests and ops tooling to block until all queued work completes, which we use in new unit tests to assert withdrawals are dispatched per currency.

### Operations & Observability

- `/wallet/admin/jobs/status` (admin-only) returns `WalletJobStatusResponse`, surfacing scheduler state, last error, run cadence, and queue metrics for dashboards.
- Queue metrics (per-shard pending depth plus success/failure counters) should feed alerts when backlog exceeds SLA or failures spike.
- Because the queue is in-process today, Redis/Arq can replace the backing implementation later without changing the public API or admin tooling.

### High-Throughput Wallet Job Architecture

To keep deposit scans, confirmation updates, and withdrawal broadcasts responsive under sustained load, the production deployment will shard wallet work by currency and rely on lightweight asynchronous workers. Each worker owns a single chain (or slice of users) and communicates through Redis for queuing and Postgres for durable state so no single job loop becomes a bottleneck.

```mermaid
flowchart LR
    subgraph Clients
        API[FastAPI /wallet endpoints]
    end

    subgraph Orchestrators
        S1[Deposit Scan Scheduler]
        S2[Withdrawal Processor Scheduler]
        S3[Confirmation Update Scheduler]
        Q[(Redis/Arq Queues per currency)]
    end

    subgraph Workers
        WBTC1[(BTC Worker A)]
        WBTC2[(BTC Worker B)]
        WLTC[(LTC Worker)]
        WDOGE[(DOGE Worker)]
    end

    subgraph DataPlane
        DB[(Postgres + audit logs)]
        RPCBTC[[bitcoind]]
        RPCLTC[[litecoind]]
        RPCDOGE[[dogecoind]]
    end

    API --> DB
    API --> Q
    S1 --> Q
    S2 --> Q
    S3 --> Q
    Q --> WBTC1
    Q --> WBTC2
    Q --> WLTC
    Q --> WDOGE
    WBTC1 --> DB
    WBTC2 --> DB
    WLTC --> DB
    WDOGE --> DB
    WBTC1 --> RPCBTC
    WBTC2 --> RPCBTC
    WLTC --> RPCLTC
    WDOGE --> RPCDOGE
    API <-->|metrics/alerts| DB
```

Implementation guidance:

1. **Shard-per-currency worker pools** keep RPC sessions hot and isolate slow chains (e.g., DOGE) from impacting BTC.
2. **Async queueing** decouples HTTP latency from heavy RPC calls; the API enqueues work and returns immediately.
3. **Idempotent DB operations with `FOR UPDATE SKIP LOCKED`** allow multiple workers on the same shard when TPS increases.
4. **Observability hooks (metrics, tracing, structured logs)** feed dashboards/alerts so operators can add workers before queue depth causes delays.

---

## Permissions

### New Permission Codes

```python
# Add to txwtf/core/codes.py PermissionCodeInfo

# Wallet permissions
"WalletDepositAddressGet": "Get deposit addresses for own account",
"WalletDepositAddressGetAny": "ADMIN: Get deposit addresses for any user",
"WalletDepositHistoryGet": "View own deposit history",
"WalletDepositHistoryGetAny": "ADMIN: View any user's deposit history",

"WalletWithdrawalCreate": "Create withdrawal requests from own accounts",
"WalletWithdrawalCancel": "Cancel own pending withdrawals",
"WalletWithdrawalHistoryGet": "View own withdrawal history",
"WalletWithdrawalHistoryGetAny": "ADMIN: View any user's withdrawal history",
"WalletWithdrawalApprove": "ADMIN: Approve pending withdrawals",
"WalletWithdrawalReject": "ADMIN: Reject pending withdrawals",

"WalletSettingsGet": "View own wallet settings",
"WalletSettingsSet": "Modify own wallet settings",
"WalletSettingsGetAny": "ADMIN: View any user's wallet settings",
"WalletSettingsSetAny": "ADMIN: Modify any user's wallet settings",

"WalletAdminStatus": "ADMIN: View wallet daemon status",
"WalletAdminLoadUnload": "ADMIN: Load/unload wallet files",
"WalletAdminExportImport": "ADMIN: Export/import wallet keys",
"WalletAdminConfig": "ADMIN: Modify wallet configuration",

# Email permissions
"EmailVerificationSend": "Send email verification to own address",
"EmailVerificationVerify": "Verify own email address",
"EmailConfigGet": "ADMIN: View email configuration",
"EmailConfigSet": "ADMIN: Modify email configuration",
"EmailTestSend": "ADMIN: Send test emails",
```

### Permission Groups Update

```python
# Add to wallet_admin group
wallet_admin = (
    PermissionCode.WalletDepositAddressGetAny,
    PermissionCode.WalletDepositHistoryGetAny,
    PermissionCode.WalletWithdrawalHistoryGetAny,
    PermissionCode.WalletWithdrawalApprove,
    PermissionCode.WalletWithdrawalReject,
    PermissionCode.WalletSettingsGetAny,
    PermissionCode.WalletSettingsSetAny,
    PermissionCode.WalletAdminStatus,
    PermissionCode.WalletAdminLoadUnload,
    PermissionCode.WalletAdminExportImport,
    PermissionCode.WalletAdminConfig,
    PermissionCode.EmailConfigGet,
    PermissionCode.EmailConfigSet,
    PermissionCode.EmailTestSend,
)

# Add to regular user group
user_wallet = (
    PermissionCode.WalletDepositAddressGet,
    PermissionCode.WalletDepositHistoryGet,
    PermissionCode.WalletWithdrawalCreate,
    PermissionCode.WalletWithdrawalCancel,
    PermissionCode.WalletWithdrawalHistoryGet,
    PermissionCode.WalletSettingsGet,
    PermissionCode.WalletSettingsSet,
    PermissionCode.EmailVerificationSend,
    PermissionCode.EmailVerificationVerify,
)
```

---

## Configuration

### Environment Variables

```bash
# Wallet RPC (can also be configured via database)
TXWTF_BTC_RPC_HOST=127.0.0.1
TXWTF_BTC_RPC_PORT=8332
TXWTF_BTC_RPC_USER=bitcoin
TXWTF_BTC_RPC_PASSWORD=secret

TXWTF_LTC_RPC_HOST=127.0.0.1
TXWTF_LTC_RPC_PORT=9332
TXWTF_LTC_RPC_USER=litecoin
TXWTF_LTC_RPC_PASSWORD=secret

TXWTF_DOGE_RPC_HOST=127.0.0.1
TXWTF_DOGE_RPC_PORT=22555
TXWTF_DOGE_RPC_USER=dogecoin
TXWTF_DOGE_RPC_PASSWORD=secret

# Email SMTP
TXWTF_SMTP_HOST=smtp.example.com
TXWTF_SMTP_PORT=587
TXWTF_SMTP_USER=noreply@tx.wtf
TXWTF_SMTP_PASSWORD=secret
TXWTF_SMTP_FROM=TX.WTF <noreply@tx.wtf>
TXWTF_SMTP_USE_TLS=true
```

### Default Configuration Values

| Setting | Default | Description |
|---------|---------|-------------|
| BTC confirmations | 6 | Blocks before crediting |
| LTC confirmations | 6 | Blocks before crediting |
| DOGE confirmations | 20 | Blocks before crediting (faster block time) |
| Default fee target | 6 blocks | For estimatesmartfee |
| Verification expiry | 15 minutes | Email code validity |
| Max verification attempts | 5 | Before code invalidation |
| System auto-approve | 0.1 | Max auto-approval in coin units |

---

## Testing Strategy

### Unit Tests

- RPC client mock tests
- Fee calculation tests
- Address validation tests
- Threshold logic tests
- Email service tests
- Endpoint selection + priority/weight tests

### Integration Tests

- Full deposit flow (regtest)
- Full withdrawal flow (regtest)
- 2FA verification flow
- Approval workflow tests
- Multi-endpoint failover smoke test (primary outage -> backup)

### Test Utilities

- Regtest network setup scripts
- Test wallet with funded addresses
- Mock SMTP server for email tests

---

## Implementation Todo List

### Phase 1: Foundation (Email & Models)

1. [x] **Add new error codes** to `txwtf/core/codes.py`
   - Add wallet and email error codes to ErrorCode enum

2. [x] **Add new permission codes** to `txwtf/core/codes.py`
   - Add all wallet and email permissions
   - Update permission groups

3. [x] **Add notification types** to `txwtf/core/model.py`
   - DEPOSIT_DETECTED, DEPOSIT_CONFIRMED, DEPOSIT_CREDITED
   - WITHDRAWAL_PENDING, WITHDRAWAL_APPROVED, WITHDRAWAL_BROADCAST, WITHDRAWAL_CONFIRMED
   - EMAIL_VERIFICATION_SENT

4. [x] **Create new database models** in `txwtf/core/model.py`
   - WalletType enum
   - DepositStatus enum
   - WithdrawalStatus enum
   - EmailVerificationPurpose enum
   - WalletConfig model
   - DepositAddress model
   - ExternalDeposit model
   - ExternalWithdrawal model
   - UserWalletSettings model
   - EmailVerification model
   - EmailConfig model

5. [x] **Create Alembic migration**
   - Generate migration for all new tables
   - Add default WalletConfig records (BTC, LTC, DOGE - disabled)
   - Add default EmailConfig record

6. [x] **Create email service** (`txwtf/core/email.py`)
   - EmailService class
   - SMTP sending with aiosmtplib
   - Verification code generation and hashing
   - Code verification logic
   - Email templates

7. [x] **Add email error class** to `txwtf/core/errors.py`
   - EmailError exception

8. [x] **Create email API endpoints** in `txwtf/api/__init__.py`
   - POST /email/send-verification
   - POST /email/verify
   - GET /email/config (admin)
   - PUT /email/config (admin)
   - POST /email/test (admin)

9. [~] **Add email UI to frontend** *(Playwright E2E tests exist, but no dedicated component unit tests)*
   - Email verification button in profile
   - Verification code input modal
   - Admin email config panel in settings

10. [x] **Write email tests**
    - Unit tests for EmailService
    - Integration tests with mock SMTP

### Phase 2: Wallet RPC Integration

11. [x] **Add wallet error class** to `txwtf/core/errors.py`
    - WalletError exception

12. [x] **Create wallet module structure**
    - `txwtf/core/wallet/__init__.py`
    - `txwtf/core/wallet/rpc.py`
    - `txwtf/core/wallet/deposit.py`
    - `txwtf/core/wallet/withdrawal.py`
    - `txwtf/core/wallet/admin.py`
    - `txwtf/core/wallet/fees.py`

13. [x] **Implement BitcoinRPC client** (`txwtf/core/wallet/rpc.py`)
    - Async RPC client with aiohttp
    - All required RPC methods
    - Error handling and timeouts

14. [x] **Implement deposit handler** (`txwtf/core/wallet/deposit.py`)
    - get_or_create_deposit_address
    - process_incoming_deposits
    - update_deposit_confirmations
    - credit_confirmed_deposit

15. [x] **Implement withdrawal handler** (`txwtf/core/wallet/withdrawal.py`)
    - create_withdrawal_request
    - verify_withdrawal_2fa
    - approve_withdrawal (admin)
    - reject_withdrawal (admin)
    - cancel_withdrawal (user)
    - process_approved_withdrawal
    - update_withdrawal_confirmations

16. [x] **Implement fee estimation** (`txwtf/core/wallet/fees.py`)
    - estimate_withdrawal_fee
    - validate_user_fee_rate

17. [~] **Implement admin operations** (`txwtf/core/wallet/admin.py`) *(core ops done; endpoint CRUD + health APIs still missing)*
    - get_wallet_status
    - load_wallet_file
    - unload_wallet_file
    - backup_wallet
    - export_wallet_keys
    - import_wallet_keys
    - update_wallet_config
    - wallet endpoint CRUD (list/create/update/delete/toggle)
    - endpoint health + priority management APIs

### Phase 3: API & Jobs

18. [~] **Create wallet API endpoints** in `txwtf/api/__init__.py` *(core endpoints done; wallet endpoint CRUD routes still missing)*
    - Deposit endpoints (address, history, details)
    - Withdrawal endpoints (create, cancel, verify-2fa, history, details, fee-estimate)
    - User settings endpoints
    - Admin endpoints (status, load, unload, backup, export, import, config, approvals)

19. [x] **Create API request/response models** in `txwtf/api/model.py`
    - DepositAddressResponse
    - DepositHistoryResponse
    - WithdrawalRequest
    - WithdrawalResponse
    - WalletSettingsRequest/Response
    - WalletStatusResponse
    - WalletConfigRequest/Response

20. [x] **Extend background jobs** (`txwtf/core/jobs.py`)
    - WalletJobManager class
    - scan_deposits_job
    - update_confirmations_job
    - process_withdrawals_job
    - cleanup_expired_codes_job

21. [x] **Register jobs in app startup** (`txwtf/api/__init__.py`)
    - Start WalletJobManager with app lifespan

### Phase 4: Frontend

22. [~] **Create deposit UI** *(Playwright E2E tests exist; no Jest component unit tests)*
    - Deposit modal/screen
    - Currency selector
    - Address display with QR code
    - Pending deposits list
    - Deposit history table

23. [~] **Create withdrawal UI** *(Playwright E2E tests exist; no Jest component unit tests)*
    - Withdrawal modal/screen
    - Address input with validation
    - Amount input with balance display
    - Fee estimate display
    - Custom fee toggle (advanced)
    - 2FA code input section
    - Pending/history tables

24. [~] **Create wallet settings UI** *(Playwright E2E tests exist; no Jest component unit tests)*
    - Per-currency settings cards
    - Auto-approval threshold control
    - 2FA toggle
    - Notification preferences
    - Default address field

25. [~] **Create wallet admin UI** *(Playwright E2E tests exist; no Jest component unit tests)*
    - Wallet status dashboard
    - Per-currency status cards
    - Load/unload controls
    - Export/import buttons
    - Pending approval queue
    - Configuration forms

26. [~] **Update navigation and menus** *(Playwright E2E tests verify permission gating; no unit tests)*
    - Add wallet menu items
    - Permission-based visibility

### Phase 5: Testing & Documentation

27. [~] **Write RPC client tests** *(RPC exercised indirectly via monkeypatches; no dedicated BitcoinRPC.call() unit tests)*
    - Mock-based unit tests
    - Response parsing tests

28. [x] **Write deposit flow tests**
    - Address generation
    - Transaction detection
    - Confirmation tracking
    - Credit logic

29. [~] **Write withdrawal flow tests** *(basic flows covered; 2FA-specific flow test missing)*
    - Request creation
    - Threshold logic
    - 2FA flow
    - Approval flow
    - Broadcast logic

30. [~] **Write integration tests** *(deposit+withdrawal smoke test with RegtestRPCStub done; dedicated 2FA e2e test missing)*
    - Full deposit flow (with regtest)
    - Full withdrawal flow (with regtest)
    - 2FA end-to-end

31. [x] **Update pyproject.toml**
    - Add aiohttp dependency
    - Add aiosmtplib dependency
    - Add qrcode dependency (for QR generation)

32. [x] **Update README.md**
    - Document wallet setup
    - Document email configuration
    - Document RPC requirements

33. [x] **Create WALLET_SETUP.md**
    - bitcoind/litecoind/dogecoind installation
    - RPC configuration
    - Security best practices

---

## Appendix

### Coin-Specific Configuration

| Coin | Default Port | Confirmations | Address Prefix |
|------|--------------|---------------|----------------|
| BTC | 8332 | 6 | 1, 3, bc1 |
| LTC | 9332 | 6 | L, M, ltc1 |
| DOGE | 22555 | 20 | D |

### References

- [Bitcoin Core RPC Documentation](https://developer.bitcoin.org/reference/rpc/)
- [Litecoin Core](https://github.com/litecoin-project/litecoin)
- [Dogecoin Core](https://github.com/dogecoin/dogecoin)
- [aiosmtplib Documentation](https://aiosmtplib.readthedocs.io/)
