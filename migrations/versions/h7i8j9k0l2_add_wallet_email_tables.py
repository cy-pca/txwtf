"""Add wallet and email verification tables

Revision ID: h7i8j9k0l2
Revises: g6h7i8j9k0l1
Create Date: 2026-02-12 04:00:00.000000

"""
from decimal import Decimal
from typing import List, Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "h7i8j9k0l2"
down_revision: Union[str, None] = "g6h7i8j9k0l1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


NUMERIC = sa.Numeric(precision=28, scale=10)

def upgrade() -> None:
    bind = op.get_bind()

    def table_exists(table_name: str) -> bool:
        return sa.inspect(bind).has_table(table_name)

    def index_exists(table_name: str, index_name: str) -> bool:
        if not table_exists(table_name):
            return False
        inspector = sa.inspect(bind)
        try:
            indexes = inspector.get_indexes(table_name)
        except sa.exc.NoSuchTableError:
            return False
        return any(index.get("name") == index_name for index in indexes)

    walletconfig_created = False
    if not table_exists("walletconfig"):
        op.create_table(
        "walletconfig",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("metadata_id", sa.Integer(), nullable=True),
        sa.Column("currency_symbol", sa.String(length=16), nullable=False),
        sa.Column("wallet_type", sa.String(length=32), nullable=False, server_default="bitcoin_rpc"),
        sa.Column("rpc_host", sa.String(length=256), nullable=False, server_default="127.0.0.1"),
        sa.Column("rpc_port", sa.Integer(), nullable=False, server_default="8332"),
        sa.Column("rpc_user", sa.String(length=256), nullable=False, server_default=""),
        sa.Column("rpc_password", sa.String(length=256), nullable=False, server_default=""),
        sa.Column("wallet_name", sa.String(length=256), nullable=True),
        sa.Column("required_confirmations", sa.Integer(), nullable=False, server_default="6"),
        sa.Column("default_fee_rate", NUMERIC, nullable=False, server_default="0.0001"),
        sa.Column("min_fee_rate", NUMERIC, nullable=False, server_default="0.00001"),
        sa.Column("max_fee_rate", NUMERIC, nullable=False, server_default="0.01"),
        sa.Column("min_deposit", NUMERIC, nullable=False, server_default="0.0001"),
        sa.Column("min_withdrawal", NUMERIC, nullable=False, server_default="0.0001"),
        sa.Column("max_withdrawal", NUMERIC, nullable=False, server_default="0"),
        sa.Column("system_auto_approve_threshold", NUMERIC, nullable=False, server_default="0.1"),
        sa.Column("verification_required_for_withdrawals", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("hot_wallet_loaded", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
        sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("currency_symbol", name="uix_wallet_currency"),
    )
        walletconfig_created = True

    emailconfig_created = False
    if not table_exists("emailconfig"):
        op.create_table(
        "emailconfig",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("metadata_id", sa.Integer(), nullable=True),
        sa.Column("smtp_host", sa.String(length=256), nullable=False, server_default="localhost"),
        sa.Column("smtp_port", sa.Integer(), nullable=False, server_default="587"),
        sa.Column("smtp_user", sa.String(length=256), nullable=True),
        sa.Column("smtp_password", sa.String(length=256), nullable=True),
        sa.Column("smtp_use_tls", sa.Boolean(), nullable=False, server_default="1"),
        sa.Column("smtp_use_ssl", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("from_email", sa.String(length=256), nullable=False, server_default="noreply@tx.wtf"),
        sa.Column("from_name", sa.String(length=256), nullable=False, server_default="TX.WTF"),
        sa.Column("reply_to_email", sa.String(length=256), nullable=True),
        sa.Column("max_emails_per_minute", sa.Integer(), nullable=False, server_default="60"),
        sa.Column("max_emails_per_user_per_hour", sa.Integer(), nullable=False, server_default="10"),
        sa.Column("verification_code_length", sa.Integer(), nullable=False, server_default="6"),
        sa.Column("verification_code_expiry_minutes", sa.Integer(), nullable=False, server_default="15"),
        sa.Column("email_enabled", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("verification_required_for_withdrawals", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
        sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
        emailconfig_created = True

    depositaddress_created = False
    if not table_exists("depositaddress"):
        op.create_table(
        "depositaddress",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("metadata_id", sa.Integer(), nullable=True),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("currency_symbol", sa.String(length=16), nullable=False),
        sa.Column("address", sa.String(length=256), nullable=False),
        sa.Column("derivation_path", sa.String(length=64), nullable=True),
        sa.Column("address_index", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
        sa.Column("last_checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("active", sa.Boolean(), nullable=False, server_default="1"),
        sa.Column("archived", sa.Boolean(), nullable=False, server_default="0"),
        sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("address", name="uix_deposit_address"),
    )
        depositaddress_created = True
    if depositaddress_created or not index_exists("depositaddress", "ix_depositaddress_user_id"):
        op.create_index("ix_depositaddress_user_id", "depositaddress", ["user_id"])
    if depositaddress_created or not index_exists("depositaddress", "ix_depositaddress_currency_symbol"):
        op.create_index("ix_depositaddress_currency_symbol", "depositaddress", ["currency_symbol"])
    if depositaddress_created or not index_exists("depositaddress", "ix_depositaddress_address"):
        op.create_index("ix_depositaddress_address", "depositaddress", ["address"])

    userwalletsettings_created = False
    if not table_exists("userwalletsettings"):
        op.create_table(
        "userwalletsettings",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("metadata_id", sa.Integer(), nullable=True),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("currency_symbol", sa.String(length=16), nullable=False),
        sa.Column("auto_approve_threshold", NUMERIC, nullable=False, server_default="0"),
        sa.Column("require_2fa_for_withdrawals", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("email_on_deposit_detected", sa.Boolean(), nullable=False, server_default="1"),
        sa.Column("email_on_deposit_confirmed", sa.Boolean(), nullable=False, server_default="1"),
        sa.Column("email_on_withdrawal_approved", sa.Boolean(), nullable=False, server_default="1"),
        sa.Column("email_on_withdrawal_confirmed", sa.Boolean(), nullable=False, server_default="1"),
        sa.Column("default_withdrawal_address", sa.String(length=256), nullable=True),
        sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "currency_symbol", name="uix_user_wallet_settings"),
    )
        userwalletsettings_created = True
    if userwalletsettings_created or not index_exists("userwalletsettings", "ix_userwalletsettings_user_id"):
        op.create_index("ix_userwalletsettings_user_id", "userwalletsettings", ["user_id"])
    if userwalletsettings_created or not index_exists("userwalletsettings", "ix_userwalletsettings_currency_symbol"):
        op.create_index("ix_userwalletsettings_currency_symbol", "userwalletsettings", ["currency_symbol"])

    emailverification_created = False
    if not table_exists("emailverification"):
        op.create_table(
        "emailverification",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("metadata_id", sa.Integer(), nullable=True),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("email", sa.String(length=256), nullable=False),
        sa.Column("purpose", sa.String(length=32), nullable=False),
        sa.Column("code", sa.String(length=32), nullable=False),
        sa.Column("code_hash", sa.String(length=128), nullable=False),
        sa.Column("related_id", sa.Integer(), nullable=True),
        sa.Column("related_type", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("max_attempts", sa.Integer(), nullable=False, server_default="5"),
        sa.Column("verified", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ip_address", sa.String(length=64), nullable=True),
        sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
        emailverification_created = True
    if emailverification_created or not index_exists("emailverification", "ix_emailverification_user_id"):
        op.create_index("ix_emailverification_user_id", "emailverification", ["user_id"])
    if emailverification_created or not index_exists("emailverification", "ix_emailverification_purpose"):
        op.create_index("ix_emailverification_purpose", "emailverification", ["purpose"])

    externaldeposit_created = False
    if not table_exists("externaldeposit"):
        op.create_table(
        "externaldeposit",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("metadata_id", sa.Integer(), nullable=True),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("deposit_address_id", sa.Integer(), nullable=False),
        sa.Column("currency_symbol", sa.String(length=16), nullable=False),
        sa.Column("tx_hash", sa.String(length=128), nullable=False),
        sa.Column("vout_index", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("amount", NUMERIC, nullable=False),
        sa.Column("confirmations", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("required_confirmations", sa.Integer(), nullable=False, server_default="6"),
        sa.Column("block_hash", sa.String(length=128), nullable=True),
        sa.Column("block_height", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="pending_confirmation"),
        sa.Column("credited_ledger_entry_id", sa.Integer(), nullable=True),
        sa.Column("credited_account_id", sa.Integer(), nullable=True),
        sa.Column("detected_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("credited_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_message", sa.String(length=1024), nullable=True),
        sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"]),
        sa.ForeignKeyConstraint(["deposit_address_id"], ["depositaddress.id"]),
        sa.ForeignKeyConstraint(["credited_account_id"], ["bankaccount.id"]),
        sa.ForeignKeyConstraint(["credited_ledger_entry_id"], ["ledgerentry.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tx_hash", "vout_index", name="uix_deposit_txid_vout"),
    )
        externaldeposit_created = True
    if externaldeposit_created or not index_exists("externaldeposit", "ix_externaldeposit_currency_symbol"):
        op.create_index("ix_externaldeposit_currency_symbol", "externaldeposit", ["currency_symbol"])
    if externaldeposit_created or not index_exists("externaldeposit", "ix_externaldeposit_status"):
        op.create_index("ix_externaldeposit_status", "externaldeposit", ["status"])
    if externaldeposit_created or not index_exists("externaldeposit", "ix_externaldeposit_tx_hash"):
        op.create_index("ix_externaldeposit_tx_hash", "externaldeposit", ["tx_hash"])

    externalwithdrawal_created = False
    if not table_exists("externalwithdrawal"):
        op.create_table(
        "externalwithdrawal",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("metadata_id", sa.Integer(), nullable=True),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("currency_symbol", sa.String(length=16), nullable=False),
        sa.Column("to_address", sa.String(length=256), nullable=False),
        sa.Column("amount", NUMERIC, nullable=False),
        sa.Column("network_fee", NUMERIC, nullable=False),
        sa.Column("total_deducted", NUMERIC, nullable=False),
        sa.Column("estimated_fee_rate", NUMERIC, nullable=False, server_default="0"),
        sa.Column("user_fee_override", NUMERIC, nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="pending_approval"),
        sa.Column("auto_approved", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("approved_by_user_id", sa.Integer(), nullable=True),
        sa.Column("requires_2fa", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("twofa_verified", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("twofa_code_id", sa.Integer(), nullable=True),
        sa.Column("tx_hash", sa.String(length=128), nullable=True),
        sa.Column("confirmations", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("block_hash", sa.String(length=128), nullable=True),
        sa.Column("block_height", sa.Integer(), nullable=True),
        sa.Column("debit_ledger_entry_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("broadcast_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_message", sa.String(length=1024), nullable=True),
        sa.Column("retry_count", sa.Integer(), nullable=False, server_default="0"),
        sa.ForeignKeyConstraint(["metadata_id"], ["objectmetadata.id"]),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"]),
        sa.ForeignKeyConstraint(["account_id"], ["bankaccount.id"]),
        sa.ForeignKeyConstraint(["approved_by_user_id"], ["user.id"]),
        sa.ForeignKeyConstraint(["twofa_code_id"], ["emailverification.id"]),
        sa.ForeignKeyConstraint(["debit_ledger_entry_id"], ["ledgerentry.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
        externalwithdrawal_created = True
    if externalwithdrawal_created or not index_exists("externalwithdrawal", "ix_externalwithdrawal_user_id"):
        op.create_index("ix_externalwithdrawal_user_id", "externalwithdrawal", ["user_id"])
    if externalwithdrawal_created or not index_exists("externalwithdrawal", "ix_externalwithdrawal_currency_symbol"):
        op.create_index("ix_externalwithdrawal_currency_symbol", "externalwithdrawal", ["currency_symbol"])
    if externalwithdrawal_created or not index_exists("externalwithdrawal", "ix_externalwithdrawal_status"):
        op.create_index("ix_externalwithdrawal_status", "externalwithdrawal", ["status"])
    if externalwithdrawal_created or not index_exists("externalwithdrawal", "ix_externalwithdrawal_tx_hash"):
        op.create_index("ix_externalwithdrawal_tx_hash", "externalwithdrawal", ["tx_hash"])

    # Seed default wallet configurations (disabled by default)
    wallet_table = sa.table(
        "walletconfig",
        sa.column("currency_symbol", sa.String(length=16)),
        sa.column("wallet_type", sa.String(length=32)),
        sa.column("rpc_host", sa.String(length=256)),
        sa.column("rpc_port", sa.Integer()),
        sa.column("rpc_user", sa.String(length=256)),
        sa.column("rpc_password", sa.String(length=256)),
        sa.column("required_confirmations", sa.Integer()),
        sa.column("default_fee_rate", NUMERIC),
        sa.column("min_fee_rate", NUMERIC),
        sa.column("max_fee_rate", NUMERIC),
        sa.column("min_deposit", NUMERIC),
        sa.column("min_withdrawal", NUMERIC),
        sa.column("max_withdrawal", NUMERIC),
        sa.column("system_auto_approve_threshold", NUMERIC),
        sa.column("verification_required_for_withdrawals", sa.Boolean()),
        sa.column("enabled", sa.Boolean()),
        sa.column("hot_wallet_loaded", sa.Boolean()),
    )
    wallet_defaults = [
        {
            "currency_symbol": "BTC",
            "wallet_type": "bitcoin_rpc",
            "rpc_port": 8332,
            "required_confirmations": 6,
        },
        {
            "currency_symbol": "LTC",
            "wallet_type": "bitcoin_rpc",
            "rpc_port": 9332,
            "required_confirmations": 6,
        },
        {
            "currency_symbol": "DOGE",
            "wallet_type": "bitcoin_rpc",
            "rpc_port": 22555,
            "required_confirmations": 20,
        },
    ]

    wallet_type_enum_name: Union[str, None] = None
    allowed_wallet_types: List[str] = []
    if table_exists("walletconfig"):
        for column in sa.inspect(bind).get_columns("walletconfig"):
            if column.get("name") == "wallet_type":
                column_type = column.get("type")
                if column_type is not None and hasattr(column_type, "enums"):
                    wallet_type_enum_name = column_type.name
                    allowed_wallet_types = list(column_type.enums or [])
                break

    wallet_seed_rows = [
        {
            "currency_symbol": record["currency_symbol"],
            "wallet_type": (
                record["wallet_type"]
                if not allowed_wallet_types
                else (
                    record["wallet_type"]
                    if record["wallet_type"] in allowed_wallet_types
                    else allowed_wallet_types[0]
                )
            ),
            "rpc_host": "127.0.0.1",
            "rpc_port": record["rpc_port"],
            "rpc_user": "",
            "rpc_password": "",
            "required_confirmations": record["required_confirmations"],
            "default_fee_rate": Decimal("0.0001"),
            "min_fee_rate": Decimal("0.00001"),
            "max_fee_rate": Decimal("0.01"),
            "min_deposit": Decimal("0.0001"),
            "min_withdrawal": Decimal("0.0001"),
            "max_withdrawal": Decimal("0"),
            "system_auto_approve_threshold": Decimal("0.1"),
            "verification_required_for_withdrawals": False,
            "enabled": False,
            "hot_wallet_loaded": False,
        }
        for record in wallet_defaults
    ]

    wallet_rows = bind.execute(sa.text("SELECT COUNT(*) FROM walletconfig")).scalar()
    if walletconfig_created or wallet_rows == 0:
        if wallet_type_enum_name:
            wallet_insert_sql = sa.text(
                f"""
                INSERT INTO walletconfig (
                    currency_symbol,
                    wallet_type,
                    rpc_host,
                    rpc_port,
                    rpc_user,
                    rpc_password,
                    required_confirmations,
                    default_fee_rate,
                    min_fee_rate,
                    max_fee_rate,
                    min_deposit,
                    min_withdrawal,
                    max_withdrawal,
                    system_auto_approve_threshold,
                    verification_required_for_withdrawals,
                    enabled,
                    hot_wallet_loaded
                ) VALUES (
                    :currency_symbol,
                    CAST(:wallet_type AS {wallet_type_enum_name}),
                    :rpc_host,
                    :rpc_port,
                    :rpc_user,
                    :rpc_password,
                    :required_confirmations,
                    :default_fee_rate,
                    :min_fee_rate,
                    :max_fee_rate,
                    :min_deposit,
                    :min_withdrawal,
                    :max_withdrawal,
                    :system_auto_approve_threshold,
                    :verification_required_for_withdrawals,
                    :enabled,
                    :hot_wallet_loaded
                )
                """
            )
            for row in wallet_seed_rows:
                bind.execute(wallet_insert_sql, row)
        else:
            op.bulk_insert(wallet_table, wallet_seed_rows)

    # Seed a baseline email configuration so the admin UI has something to edit
    email_table = sa.table(
        "emailconfig",
        sa.column("smtp_host", sa.String(length=256)),
        sa.column("smtp_port", sa.Integer()),
        sa.column("smtp_user", sa.String(length=256)),
        sa.column("smtp_password", sa.String(length=256)),
        sa.column("smtp_use_tls", sa.Boolean()),
        sa.column("smtp_use_ssl", sa.Boolean()),
        sa.column("from_email", sa.String(length=256)),
        sa.column("from_name", sa.String(length=256)),
        sa.column("reply_to_email", sa.String(length=256)),
        sa.column("max_emails_per_minute", sa.Integer()),
        sa.column("max_emails_per_user_per_hour", sa.Integer()),
        sa.column("verification_code_length", sa.Integer()),
        sa.column("verification_code_expiry_minutes", sa.Integer()),
        sa.column("email_enabled", sa.Boolean()),
        sa.column("verification_required_for_withdrawals", sa.Boolean()),
    )
    email_rows = bind.execute(sa.text("SELECT COUNT(*) FROM emailconfig")).scalar()
    if emailconfig_created or email_rows == 0:
        op.bulk_insert(
            email_table,
            [
                {
                    "smtp_host": "localhost",
                    "smtp_port": 587,
                    "smtp_user": None,
                    "smtp_password": None,
                    "smtp_use_tls": True,
                    "smtp_use_ssl": False,
                    "from_email": "noreply@tx.wtf",
                    "from_name": "TX.WTF",
                    "reply_to_email": None,
                    "max_emails_per_minute": 60,
                    "max_emails_per_user_per_hour": 10,
                    "verification_code_length": 6,
                    "verification_code_expiry_minutes": 15,
                    "email_enabled": False,
                    "verification_required_for_withdrawals": False,
                }
            ],
        )


def downgrade() -> None:
    op.drop_index("ix_externalwithdrawal_tx_hash", table_name="externalwithdrawal")
    op.drop_index("ix_externalwithdrawal_status", table_name="externalwithdrawal")
    op.drop_index("ix_externalwithdrawal_currency_symbol", table_name="externalwithdrawal")
    op.drop_index("ix_externalwithdrawal_user_id", table_name="externalwithdrawal")
    op.drop_table("externalwithdrawal")

    op.drop_index("ix_externaldeposit_tx_hash", table_name="externaldeposit")
    op.drop_index("ix_externaldeposit_status", table_name="externaldeposit")
    op.drop_index("ix_externaldeposit_currency_symbol", table_name="externaldeposit")
    op.drop_table("externaldeposit")

    op.drop_index("ix_emailverification_purpose", table_name="emailverification")
    op.drop_index("ix_emailverification_user_id", table_name="emailverification")
    op.drop_table("emailverification")

    op.drop_index("ix_userwalletsettings_currency_symbol", table_name="userwalletsettings")
    op.drop_index("ix_userwalletsettings_user_id", table_name="userwalletsettings")
    op.drop_table("userwalletsettings")

    op.drop_index("ix_depositaddress_address", table_name="depositaddress")
    op.drop_index("ix_depositaddress_currency_symbol", table_name="depositaddress")
    op.drop_index("ix_depositaddress_user_id", table_name="depositaddress")
    op.drop_table("depositaddress")

    op.drop_table("emailconfig")
    op.drop_table("walletconfig")