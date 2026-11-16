# TX.WTF Banking System

## Overview

The TX.WTF banking system provides a double-entry accounting system with support for multiple currencies, permission-based access control, and a special central bank mechanism for currency issuance.

## Core Concepts

### Bank Accounts

Bank accounts are the fundamental unit for holding currency balances.

```python
class BankAccount:
    id: int              # Unique account identifier
    user_id: int         # Owner of the account
    enabled: bool        # Whether account can transact
```

- Each user can own multiple accounts
- Accounts can have human-readable names (optional)
- Accounts can be disabled to prevent transactions

### Currencies

Currencies represent different types of value that can be tracked.

```python
class Currency:
    id: int              # Unique currency identifier
    symbol: str          # Currency symbol (e.g., "USD", "ATXCC")
    description: str     # Human-readable description
    user_id: int         # Creator/owner of the currency
```

### Account-Currency Relationship

Each account can hold multiple currencies with specific rules per currency.

```python
class BankAccountCurrency:
    account_id: int      # The account
    currency_id: int     # The currency
    allow_negative: bool # Can this account go negative?
    negative_limit: Decimal  # How negative can it go?
```

### Ledger Entries

All transactions are recorded as ledger entries.

```python
class LedgerEntry:
    id: int              # Unique entry identifier
    account_id: int      # Account affected
    currency_id: int     # Currency involved
    is_credit: bool      # True=credit (add), False=debit (subtract)
    amount: Decimal      # Amount (always positive)
    counterparty: int    # Other account in transaction
    created_time: datetime  # When transaction occurred
```

## The `__bank__` Account

The `__bank__` account is a special system account that serves as the currency issuer.

### How Currency Issuance Works

1. **Creating Currency**: When an admin creates a currency, they set a `max_issuance` amount
2. **Bank Account Setup**: The `__bank__` account is configured with:
   - `allow_negative = True` for that currency
   - `negative_limit = max_issuance`
3. **Issuing Currency**: Currency is issued by transferring FROM `__bank__` TO a user account
4. **Balance Tracking**: 
   - `__bank__` goes negative (liability)
   - User account goes positive (asset)
   - Sum of all balances = 0

### The Zero-Sum Invariant

**For every currency, the sum of all account balances (including `__bank__`) equals zero.**

This is the fundamental accounting principle of the system:

```
User A balance:    +100 ATXCC
User B balance:    +50 ATXCC  
User C balance:    +25 ATXCC
__bank__ balance:  -175 ATXCC
─────────────────────────────
Total:               0 ATXCC
```

### Currency Details

When viewing currency details, the following information is available:

| Field | Description |
|-------|-------------|
| `symbol` | Currency symbol |
| `description` | Human-readable description |
| `bank_balance` | Current `__bank__` balance (negative = issued) |
| `total_issued` | Absolute value of bank_balance |
| `max_issuance` | Maximum amount that can be issued |
| `allow_issuance` | Whether more currency can be issued |

### Fixed-Supply Assets (Final Issuance)

The system supports creating fixed-supply assets similar to Bitcoin's 21 million cap. This is achieved through the **Final Issuance** feature:

1. **How It Works**: When issuing currency, you can mark the transfer as a "Final Issuance"
2. **What Happens**: After the transfer completes, `max_issuance` is automatically set to equal `total_issued`
3. **Result**: Since `max_issuance == total_issued`, no more currency can ever be created
4. **Permanent**: This action is irreversible - the supply is forever fixed

**Example: Creating a Fixed-Supply Token**

```
1. Create currency "BTC" with max_issuance = 21000000
2. Issue 21000000 BTC to distribution wallet with "Final Issuance" checked
3. System sets max_issuance = 21000000 (total_issued)
4. allow_issuance becomes false - no more BTC can ever be minted
```

**Use Cases**:
- Limited edition collectibles
- Governance tokens with fixed voting power
- Commodity-backed currencies (e.g., 1 token = 1 oz gold)
- Scarcity-based value tokens

## Permissions

### Transfer Permissions

The transfer system uses a three-tier permission model:

| Permission | Description | Use Case |
|------------|-------------|----------|
| `BankAccountTransferAsUser` | Transfer from own account | Regular users |
| `BankAccountTransferAsGroup` | Transfer from group member accounts | Group admins |
| `BankAccountTransfer` | Transfer from any account | System admins |

### Permission Check Flow

```python
if from_account.user_id == current_user_id:
    # Transferring from own account
    require(BankAccountTransferAsUser)
elif is_user_group_admin_of(current_user, from_account.user_id):
    # Transferring from account in managed group
    require(BankAccountTransferAsGroup)
else:
    # Transferring from arbitrary account
    require(BankAccountTransfer)
```

### Other Bank Permissions

| Permission | Description |
|------------|-------------|
| `BankAccountBalance*` | View account balances |
| `BankAccountsCreate*` | Create new accounts |
| `BankAccountsGet*` | List accounts |
| `BankAccountModifyName*` | Change account names |
| `BankAccountLedgerGet*` | View ledger entries |
| `BankAccountEnableFlag` | Enable/disable accounts |
| `BankAccountAllowNegative` | Allow negative balances |
| `BankCurrencyCreate` | Create new currencies |
| `BankCurrencyGetDetails` | View currency details incl. bank data |
| `BankCurrencySetMaxIssuance` | Change currency max issuance |

## API Endpoints

### Account Operations

```
GET  /bank/account?account_name=<name>    # Get/create account by name
GET  /bank/accounts?user_id=<id>          # List user's accounts
GET  /bank/balance?account_id=<id>&currency_symbol=<sym>
POST /bank/transfer                        # Transfer between accounts
```

### Currency Operations

```
GET  /bank/currencies                      # List all currencies
GET  /bank/currencies/details              # List with bank details
GET  /bank/currency/details?currency_symbol=<sym>
PUT  /bank/currency/max_issuance          # Set max issuance
POST /bank/currency                        # Create new currency
```

### Ledger Operations

```
GET  /bank/ledger?account_id=<id>         # Get account ledger
```

## Usage Examples

### Creating and Issuing Currency

1. **Create Currency** (requires `BankCurrencyCreate`):
```javascript
await api.createCurrency("ATXCC", "ATX Crypto Club Coin", "1000000");
```

2. **Set Max Issuance** (requires `BankCurrencySetMaxIssuance`):
```javascript
await api.setCurrencyMaxIssuance("ATXCC", "5000000");
```

3. **Issue Currency** (requires `BankAccountTransfer`):
```javascript
const bankAccountId = await api.getAccount("__bank__");
const recipientId = await api.getAccount("alice");
await api.transfer(bankAccountId, recipientId, "1000", "ATXCC");
```

### User Transfer

```javascript
// Get accounts
const myAccountId = await api.getAccount("my_account");
const recipientId = await api.getAccount("bob");

// Transfer
await api.transfer(myAccountId, recipientId, "50", "ATXCC");
```

### View Balance

```javascript
const balance = await api.getBalance(myAccountId, "ATXCC");
console.log(`Balance: ${balance} ATXCC`);
```

### View Ledger

```javascript
const entries = await api.getLedger(myAccountId, "ATXCC");
for (const entry of entries) {
    const type = entry.is_credit ? "+" : "-";
    console.log(`${type}${entry.amount} from/to account ${entry.counterparty}`);
}
```

## Frontend Interface

### Currencies Modal

The Currencies modal (accessible from Main Menu for users with `BankCurrencyGetDetails` permission) provides:

1. **List View**
   - All currencies with current balances
   - Click to view details
   - Create new currency button (if permitted)

2. **Detail View**
   - Currency symbol and description (editable)
   - Total issued / max issuance
   - Bank balance (liability)
   - Issue Currency form (if permitted)

3. **Issue Currency Form**
   - Recipient autocomplete (search by username)
   - Amount to issue
   - **Final Issuance** checkbox - permanently caps supply after this transfer
   - Confirmation dialog warns about permanent nature of final issuance
   - Transfers from `__bank__` to recipient

### Bank Screen

Shows current user's account balances across all currencies.

### Transfer Screen

Simple form for transferring currency:
- Recipient account name
- Currency selection
- Amount
- Executes transfer from user's account

### Ledger Screen

Transaction history showing:
- Timestamp
- Currency
- Credit/Debit type
- Amount
- Counterparty account

## Best Practices

### Currency Design

1. **Set Reasonable Limits**: Use `max_issuance` to control inflation
2. **Fixed Supply**: Use "Final Issuance" when creating scarcity-based assets
3. **Plan Before Finalizing**: Final issuance is permanent - ensure distribution is complete first
4. **Monitor Bank Balance**: Track `__bank__` balance to see total issued
5. **Audit Regularly**: Use ledger to verify zero-sum invariant

### Account Management

1. **Name Accounts Clearly**: Use descriptive names for accounts
2. **Use Dedicated Accounts**: Consider separate accounts for different purposes
3. **Disable Unused Accounts**: Prevent transactions on inactive accounts

### Security

1. **Limit Transfer Permissions**: Only grant `BankAccountTransfer` to trusted admins
2. **Use Group Permissions**: Leverage `*AsGroup` for departmental control
3. **Audit Transfers**: Review system logs for suspicious activity

## SCRIP and Quota Contracts

`SCRIP` is the platform's internal credit currency, denominated in
`DECIMAL(20, 4)`. It is **issued by the bank** like any other
currency in this module, but plays a special role:

1. **Square purchases mint SCRIP, not services.** When a user pays
   with Square (Apple Pay / card / Cash App / etc.) the
   `txwtf.api.billing` router credits SCRIP to the buyer's account
   via the `__bank__` issuance flow. The cents-per-SCRIP exchange
   rate is configured at runtime via the `scrip / cents_per_scrip`
   site setting.
2. **Quota contracts charge a daily SCRIP debit.** Each
   `QuotaContract` row links a user to a `BillingSKU` whose
   `daily_scrip_cost` is automatically debited from the user's SCRIP
   account once per UTC day by the `run_quota_contract_charges`
   job. The contract is marked `LAPSED` when the user runs out of
   SCRIP, and re-activates automatically once the balance is
   topped up.
3. **Resources track contracts.** Mailboxes (MIAB), attachment
   storage tiers, and any future paid quota tie their lifecycle to
   the contract's status: lapsed contracts pause the underlying
   resource without destroying it.

### Attachment Storage Quotas

The `QUOTA_USER_ATTACHMENT` SKU kind backs the cloud-drive style
storage charge applied to every user's `UserFile` rows (avatars,
post attachments, mailbox exports, etc.).

- A **base `daily_scrip_cost`** is charged unconditionally once
  per day if the contract is active. The free tier
  (`attachment-storage-free`) sets this to zero.
- An **overage charge** is computed each day from the user's
  current total non-deleted `UserFile.file_size` sum:
  `ceil(max(used_bytes/GB - included_gb, 0)) * overage_per_gb`.
  Both `included_gb` and `overage_per_gb` live on the contract's
  `params_json`, copied from the SKU's `config_json` at
  contract creation / SKU change.
- New users are auto-enrolled in the free tier at signup. They
  can switch to a paid tier via
  `POST /billing/attachments/upgrade` (see
  [API_REFERENCE.md](API_REFERENCE.md)).
- Admins can audit usage via
  `GET /admin/billing/attachments/usage` (top-N by total
  storage; supports `?user_id=` filter).

### Square Catalog Sync

Each `BillingSKU` can be linked to a Square catalog item so that
in-person Square POS sales and online txwtf purchases share the
same product catalog. Two admin endpoints orchestrate the sync:

- `POST /admin/billing/skus/{code}/square/sync` — pushes the local
  SKU to Square (creates the item + variation on first call,
  updates it on subsequent calls). Persists
  `square_catalog_object_id`, `square_variation_id`, and
  `square_synced_time` on the row.
- `POST /admin/billing/square/import` with body
  `{ "create_missing": false }` — pulls Square's catalog and
  links pre-existing local SKUs by SKU code. With
  `create_missing: true`, Square items not present locally are
  inserted as disabled `SCRIP_PACK` rows for admin review.

Square is treated as the source-of-truth for **price changes** in
the dashboard but txwtf is the source-of-truth for **resource
configuration** (`config_json` — included GB, overage rate, etc.)
since those fields have no Square equivalent.
