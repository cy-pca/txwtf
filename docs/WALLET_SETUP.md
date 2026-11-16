# Wallet Setup Guide

This guide walks operators through bringing the BTC / LTC / DOGE hot wallets online for TX.WTF. It complements the [Wallet Integration specification](WALLET_INTEGRATION.md) by focusing on practical deployment steps, required configuration, and operational checks.

## Checklist

1. Install and sync Bitcoin/Litecoin/Dogecoin daemons on the wallet host.
2. Configure RPC credentials (`rpcuser` / `rpcpassword`) and open the ports only to the TX.WTF app servers.
3. Run migrations (`alembic upgrade head`) so the seeded `WalletConfig` and `EmailConfig` rows exist.
4. Use the wallet admin APIs (`/wallet/admin/config/{symbol}` plus `/wallet/admin/endpoints/{symbol}`) to store SMTP secrets and add at least one RPC endpoint (add a secondary for redundancy), then enable each currency.
5. Load the hot wallet files and confirm `/wallet/admin/jobs/status` reports the queue as running.

The sections below cover each step in detail.

## 1. Prerequisites

- Linux host with systemd (recommended) and SSD-backed storage
- PostgreSQL and Redis already running for the main TX.WTF stack
- Firewall that can restrict RPC ports to the application network only
- Latest `txwtf` container or virtualenv with Alembic migrations applied (`txwtf init-db`)
- SMTP relay credentials for withdrawal email 2FA

## 2. Install Coin Daemons

| Coin | Package | Default Data Dir | RPC Port | Notes |
|------|---------|------------------|----------|-------|
| BTC  | `bitcoin-qt` / `bitcoind` >= 26 | `~/.bitcoin/` | 8332 | Enable `txindex=1` for fast lookups |
| LTC  | `litecoind` >= 0.21           | `~/.litecoin/` | 9332 | Shares the Bitcoin-style RPC interface |
| DOGE | `dogecoind` >= 1.14           | `~/.dogecoin/` | 22555 | Higher confirmation target (20 blocks) |

Use your distribution packages or download binaries from the official projects. Ensure the daemons run under dedicated service accounts with restricted permissions.

### Node RPC differences

TX.WTF talks to all three daemons through one Bitcoin-style JSON-RPC client. Where their RPC interfaces differ, the client looks the coin up in a capability table (`txwtf/core/wallet/capabilities.py`, keyed by currency symbol; unknown symbols get Bitcoin Core behaviour) instead of failing. The table was checked on regtest against Bitcoin Core 31.1, Litecoin Core 0.21.5.8 and Dogecoin Core 1.14.9.

| | BTC (Bitcoin Core 31.1) | LTC (Litecoin Core 0.21.5.8) | DOGE (Dogecoin Core 1.14.9) |
|---|---|---|---|
| Wallet selection | `wallet_name` (`/wallet/<name>` endpoint) | `wallet_name` | **No multiwallet.** Leave `wallet_name` unset and pick the wallet file with `wallet=` in `dogecoin.conf`. A set `wallet_name` is ignored (with a log warning). |
| Load / unload / list wallets | Yes | Yes | No: the admin UI disables them and the API answers 422 |
| Fee estimate | `estimatesmartfee [n, "ECONOMICAL"]` | Same | `estimatesmartfee [n]`; a `-1` estimate falls back to `default_fee_rate` |
| `listtransactions` | Has `blockheight` | Has `blockheight`; MWEB receives have no `vout` | No `blockheight`, so deposits keep an empty block height |
| Backup / key export path | Full path on the node host | Full path on the node host | Basename only (see below) |
| Key export / import (`dumpwallet` / `importwallet`) | **Not on 31.1**, which has only descriptor wallets and no longer has these RPCs. Older nodes support them for legacy wallets only. Otherwise the API answers 422; use backups instead. | Yes (legacy wallets) | Yes |
| Hot wallet balance | From `getbalances` (31.1's `getwalletinfo` has no balance) | `getwalletinfo` | `getwalletinfo` |

**Dogecoin backups and key exports.** Dogecoin Core 1.14 ignores the directory part of the path and writes `backups/<file name>` under its network data directory: `<datadir>/backups/` on mainnet, `<datadir>/testnet3/backups/` and `<datadir>/regtest/backups/` otherwise. TX.WTF therefore sends only the file name, and the backup/export responses report the location as `"filename": "<datadir>/backups/<file name>"`. Dogecoin never overwrites an existing backup or dump, so give each one a new name (for example, a dated one). To import keys, pass the dump's absolute path on the node host, with the real data directory in place of `<datadir>`.

**Litecoin MWEB.** TX.WTF only hands out the node's default (bech32) deposit addresses and refuses to create MWEB ones, because MWEB receives have no `vout` and deposits are tracked by `(txid, vout)`. The deposit scanner skips any receive without a `vout` and logs a warning. On regtest, the block at height 432 activates MWEB and can only be mined with a peg-in transaction in the mempool (`generatetoaddress` fails with `bad-txns-vin-empty`), so a regtest setup that mines more than 431 LTC blocks must peg in first. TX.WTF's own regtest CI runs only a Bitcoin node.

## 3. Create RPC Credentials

Each daemon needs a config file (`bitcoin.conf`, `litecoin.conf`, `dogecoin.conf`) with RPC authentication enabled. Example for Bitcoin:

```
server=1
listen=1
rpcbind=127.0.0.1
rpcallowip=127.0.0.1
rpcuser=txwtf-btc
rpcpassword=change-me
wallet=txwtf-hot
txindex=1
deprecatedrpc=accounts
```

Replicate the same structure for LTC/DOGE, adjusting the `rpcuser`, `rpcpassword`, and `wallet` names. Restart each daemon after editing the configs.

## 4. Register Wallet Config Records

Alembic seeds disabled records for BTC/LTC/DOGE with sensible defaults. To verify or override them, use the admin API (requires `WalletAdminConfig` permission):

```bash
# View config
curl -s -H "Authorization: Bearer <admin-token>" \
  https://<host>/wallet/admin/config/BTC | jq

# Update RPC host/user/password or enable the wallet
curl -s -X PUT -H "Authorization: Bearer <admin-token>" \
  -H "Content-Type: application/json" \
  -d '{
        "rpc_host": "10.10.0.7",
        "rpc_user": "txwtf-btc",
        "rpc_password": "<secret>",
        "wallet_name": "txwtf-hot",
        "enabled": true
      }' \
  https://<host>/wallet/admin/config/BTC
```

Repeat for `LTC` and `DOGE`. Leave `enabled` as `false` until the daemon is reachable and synced.

## 5. Load / Unload Wallet Files

Once RPC credentials are verified, use the admin actions to load the hot wallet into memory (for multi-wallet nodes):

```bash
curl -s -X POST -H "Authorization: Bearer <admin-token>" \
  -H "Content-Type: application/json" \
  -d '{ "wallet_name": "txwtf-hot" }' \
  https://<host>/wallet/admin/load/BTC
```

If you run a single-wallet daemon such as Dogecoin Core 1.14, keep `wallet_name` empty and skip the load/unload steps. The admin config API ignores `null` values, so clear an existing name with `"wallet_name": ""`.

## 6. Configure Email for 2FA

Withdrawal 2FA and notification emails rely on the database-backed `EmailConfig` record seeded by migrations. Update it via the email API (requires `EmailConfigSet`):

```bash
curl -s -X PUT -H "Authorization: Bearer <admin-token>" \
  -H "Content-Type: application/json" \
  -d '{
        "smtp_host": "smtp.mailgun.org",
        "smtp_port": 587,
        "smtp_user": "postmaster@tx.wtf",
        "smtp_password": "<smtp-secret>",
        "smtp_use_tls": true,
        "from_email": "noreply@tx.wtf",
        "from_name": "TX.WTF",
        "email_enabled": true
      }' \
  https://<host>/email/config
```

Send a test email (`POST /email/test`) before allowing withdrawals that require 2FA.

## 7. Application Environment

Set the RPC host overrides or rely on the database config. These environment variables remain available when bootstraping new environments:

```
export TXWTF_BTC_RPC_HOST=10.10.0.7
export TXWTF_BTC_RPC_PORT=8332
export TXWTF_BTC_RPC_USER=txwtf-btc
export TXWTF_BTC_RPC_PASSWORD=change-me

export TXWTF_LTC_RPC_HOST=10.10.0.8
export TXWTF_DOGE_RPC_HOST=10.10.0.9
```

When set, they act as fallbacks during initial configuration before the admin UI updates the database rows.

### Docker Compose Toggle For Bitcoin

The production helper (`scripts/run-production.sh`) now keeps the Bitcoin Core container disabled unless you opt in. Set `ENABLE_BITCOIN_NODE=true` when invoking the script any time you need the bundled regtest daemon, for example:

```
ENABLE_BITCOIN_NODE=true ./scripts/run-production.sh --detach
```

Leaving the flag unset guarantees the bitcoin service (and its volume) are skipped so wallet development workloads do not interfere with a production deployment.

## 8. Background Jobs Checklist

1. Confirm Alembic migration `h7i8j9k0l2` has been applied.
2. Start the API so it initializes the wallet job manager (see `get_wallet_job_manager`).
3. Verify `/wallet/admin/jobs/status` shows the queue as running and shards for each enabled currency.
4. Watch logs for `wallet` job entries (`JobStarted`, `JobCompleted`).

## 9. Security Best Practices

- Restrict RPC ports to the TX.WTF application subnet; never expose them to the internet.
- Store RPC credentials in a password manager and rotate on a schedule.
- Run daemons under dedicated UNIX users with minimal permissions.
- Mount wallet data directories on encrypted disks (LUKS or equivalent).
- Take daily backups using `/wallet/admin/backup/{symbol}` and ship them to offline storage. The response's `filename` says where the node wrote the file. For DOGE, use a new file name each time (see [Node RPC differences](#node-rpc-differences)).
- Keep `enabled=false` until the daemon is fully synced to avoid partial crediting.
- Monitor reserves via `/wallet/admin/reserve/{symbol}` and alert when `reserve_percent` drops below policy.
- Require withdrawal 2FA (`verification_required_for_withdrawals=true`) for high-risk currencies.

## 10. Troubleshooting

| Symptom | Checks |
|---------|--------|
| `WalletDisabled` errors | Ensure the config row has `enabled=true` and hot wallet is loaded |
| `WalletRPCError` | Verify RPC credentials, firewall rules, and that `-rpcbind` includes the TX.WTF host. Errors for HTTP replies that are not JSON-RPC name the HTTP status and a hint (401: credentials, 403: `rpcallowip`, 404 from `/wallet/<wallet_name>`: the node has no multiwallet support, so unset `wallet_name`) |
| `WalletUnsupportedOperation` (HTTP 422) | The node or its wallet type does not offer the operation, e.g. load/unload on DOGE or key export on BTC. See [Node RPC differences](#node-rpc-differences) |
| No deposits detected | Confirm the wallet job manager is running and the daemon has `txindex=1` |
| 2FA emails not sending | Check SMTP credentials via `/email/test` and ensure `email_enabled=true` |

With the steps above, operators can consistently provision new wallet environments that satisfy the functional requirements outlined in the main wallet specification.
