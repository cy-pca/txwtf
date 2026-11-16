# Loan System Documentation

## Overview

The TXWTF loan system provides peer-to-peer lending functionality, allowing users to create loan offers, accept loans, make payments, and handle defaults. The system integrates with the existing banking infrastructure for transfers and collateral management.

## Key Features

### Loan Offers
Lenders can create loan offers specifying:
- **Currency and Principal**: The currency and amount to lend
- **Interest Rate**: Annual interest rate as a decimal (0.05 = 5%)
- **Term**: Loan duration in days
- **Interest Type**: Simple or compound interest
- **Collateral Requirements**: Optional minimum collateral amount and currency
- **Expiration**: Optional expiration date for the offer

### Collateralized Loans
Loans can require collateral:
- Collateral is held in a system escrow account during the loan term
- Collateral can be in a different currency than the loan (e.g., borrow USD, collateralize with BTC)
- On full repayment, collateral is returned to borrower
- On default, collateral is transferred to lender

### Interest Calculation

#### Simple Interest
```
Interest = Principal × Rate × (Days / 365)
```

#### Compound Interest
```
Amount = Principal × (1 + Rate/n)^(n×t)
Interest = Amount - Principal
```
Where `n` = number of compounding periods per year

### Payment Processing
- Payments are applied first to accrued interest, then to principal
- Partial payments are allowed
- When total due is paid, loan is marked as PAID_OFF
- Collateral is automatically released on payoff

### Default Handling
- Loans past due date are marked as DEFAULTED
- Collateral (if any) is transferred to lender
- Admin can trigger default processing via API

### Loan Forgiveness
- Lenders can forgive loans at any time
- Marks loan as PAID_OFF with `forgiven=true`
- Returns collateral to borrower

## Data Models

### LoanOffer
| Field | Type | Description |
|-------|------|-------------|
| id | int | Primary key |
| lender_user_id | int | User ID of lender |
| lender_account_id | int | Bank account ID of lender |
| currency_id | int | Currency being lent |
| principal_amount | Decimal | Amount to lend |
| interest_rate | Decimal | Annual interest rate |
| term_days | int | Loan duration in days |
| interest_type | int | 1=SIMPLE, 2=COMPOUND |
| compound_period_days | int | Days between compounding |
| min_collateral_amount | Decimal | Minimum collateral amount in collateral currency |
| collateral_currency_id | int | Currency for collateral |
| description | str | Optional description |
| status | int | OPEN, ACCEPTED, CANCELLED, EXPIRED |
| expires_at | datetime | When offer expires |

### Loan
| Field | Type | Description |
|-------|------|-------------|
| id | int | Primary key |
| offer_id | int | FK to original offer |
| borrower_user_id | int | User ID of borrower |
| lender_user_id | int | User ID of lender |
| principal_amount | Decimal | Loan principal |
| interest_rate | Decimal | Annual rate |
| total_interest | Decimal | Calculated total interest |
| total_due | Decimal | Principal + interest |
| amount_paid | Decimal | Total paid so far |
| collateral_amount | Decimal | Collateral held |
| status | int | PENDING, ACTIVE, PAID_OFF, DEFAULTED, CANCELLED |
| forgiven | bool | Whether loan was forgiven |
| funded_at | datetime | When loan was funded |
| due_at | datetime | Payment due date |

### LoanPayment
| Field | Type | Description |
|-------|------|-------------|
| id | int | Primary key |
| loan_id | int | FK to loan |
| amount | Decimal | Payment amount |
| principal_portion | Decimal | Applied to principal |
| interest_portion | Decimal | Applied to interest |
| paid_at | datetime | Payment timestamp |

## API Endpoints

### Loan Offers

#### Create Offer
```http
POST /loan/offer
```
```json
{
  "currency_symbol": "USD",
  "principal_amount": "10000.00",
  "interest_rate": "0.05",
  "term_days": 365,
  "interest_type": 1,
  "min_collateral_amount": "1.5",
  "collateral_currency_symbol": "BTC",
  "description": "1-year loan at 5% APR"
}
```

#### List Offers
```http
GET /loan/offers?status=1&limit=50&offset=0
```

#### Cancel Offer
```http
DELETE /loan/offer
```
```json
{
  "offer_id": 1
}
```

### Loans

#### Accept Offer
```http
POST /loan/accept
```
```json
{
  "offer_id": 1,
  "collateral_amount": "2.5"
}
```

#### Get Loan
```http
GET /loan/?loan_id=1
```

#### List Loans
```http
GET /loan/list?current_user_only=true&status=2
```

#### Make Payment
```http
POST /loan/payment
```
```json
{
  "loan_id": 1,
  "amount": "500.00"
}
```

#### Get Loan Summary
```http
GET /loan/summary?loan_id=1
```

#### Forgive Loan
```http
POST /loan/forgive
```
```json
{
  "loan_id": 1
}
```

#### Process Defaults (Admin)
```http
POST /loan/process_defaults
```

## Permissions

### User Permissions
| Permission | Description |
|------------|-------------|
| LoanOfferCreateAsUser | Create loan offers |
| LoanOfferCancelAsUser | Cancel own offers |
| LoanOfferListAsUser | List available offers |
| LoanAcceptOfferAsUser | Accept loan offers |
| LoanGetAsUser | View own loans |
| LoanListAsUser | List own loans |
| LoanMakePaymentAsUser | Make payments on loans |
| LoanForgiveAsUser | Forgive loans (as lender) |
| LoanSummaryGetAsUser | Get loan summaries |

### Admin Permissions
| Permission | Description |
|------------|-------------|
| LoanOfferCreate | Create offers for any user |
| LoanOfferCancel | Cancel any offer |
| LoanOfferList | List all offers |
| LoanAcceptOffer | Accept offers for any user |
| LoanGet | Get any loan |
| LoanList | List all loans |
| LoanMakePayment | Make payments on any loan |
| LoanForgive | Forgive any loan |
| LoanProcessDefaults | Process loan defaults |
| LoanSummaryGet | Get any loan summary |

## Client Usage

```python
from decimal import Decimal
from txwtf.client import TxwtfClient, LoanAPI

async def example():
    client = TxwtfClient("http://localhost:8086")
    client.set_token("your-jwt-token")
    
    loan = LoanAPI(client)
    
    # Create a loan offer (as lender)
    offer = await loan.create_offer(
        currency_symbol="USD",
        principal_amount=Decimal("5000"),
        interest_rate=Decimal("0.08"),
        term_days=180,
        min_collateral_amount=Decimal("1.0"),
        collateral_currency_symbol="BTC"
    )
    
    # List available offers (as borrower)
    offers = await loan.list_offers(
        currency_symbol="USD",
        max_interest_rate=Decimal("0.10")
    )
    
    # Accept an offer
    my_loan = await loan.accept_offer(
        offer_id=offers[0]["id"],
        collateral_amount=Decimal("1.0")
    )
    
    # Make payments
    await loan.make_payment(
        loan_id=my_loan["id"],
        amount=Decimal("1000")
    )
    
    # Get summary with payment history
    summary = await loan.get_summary(my_loan["id"])
    print(f"Remaining: {summary['remaining']}")
    
    await client.close()
```

## Workflow Example

### Happy Path: Loan Repaid
```
1. Lender creates offer: $10,000 at 5% for 1 year, requires 1.5 BTC collateral
2. Borrower accepts offer with 1.5 BTC collateral
   - $10,000 transferred: Lender → Borrower
   - 1.5 BTC transferred: Borrower → Escrow
3. Borrower makes payments over the year
4. Borrower pays final amount (total: $10,500)
5. Loan marked PAID_OFF
6. 1.5 BTC released: Escrow → Borrower
```

### Default Path: Collateral Seized
```
1. Lender creates offer: $5,000 at 10% for 90 days, requires 2 BTC collateral
2. Borrower accepts offer with 2 BTC collateral
3. 90 days pass, loan not fully repaid
4. Admin runs process_defaults
5. Loan marked DEFAULTED
6. 2 BTC transferred: Escrow → Lender
```

### Forgiveness Path
```
1. Loan is active with $3,000 remaining
2. Lender decides to forgive
3. Loan marked PAID_OFF, forgiven=true
4. Collateral returned to borrower
```
