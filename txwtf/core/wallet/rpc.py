"""Async Bitcoin-style RPC client for wallet integrations.

One client drives Bitcoin Core, Litecoin Core and Dogecoin Core. Where the
nodes differ it consults the :class:`NodeCapabilities` it was built with (see
:mod:`txwtf.core.wallet.capabilities`), so callers never special-case a coin.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Dict, List, Optional, Set, Tuple

import aiohttp

from txwtf.core.errors import WalletError, WalletRPCUnavailable
from txwtf.core.codes import ErrorCode

from .capabilities import BITCOIN_CORE, NodeCapabilities

logger = logging.getLogger(__name__)

# JSON-RPC error codes shared by the Bitcoin-family nodes.
RPC_METHOD_NOT_FOUND = -32601
RPC_WALLET_ERROR = -4

# Longest slice of an unusable HTTP body quoted in an error message.
_BODY_SNIPPET_CHARS = 200

# Network data directory relative to -datadir, keyed by getblockchaininfo's
# "chain". Mainnet uses -datadir itself.
_CHAIN_SUBDIRS = {"main": "", "test": "testnet3/", "regtest": "regtest/"}

# (currency, wallet_name) pairs already warned about, so a misconfigured
# single-wallet coin logs once instead of on every job tick.
_ignored_wallet_names: Set[Tuple[Optional[str], str]] = set()


@dataclass
class RPCConfig:
    """Connection configuration for wallet RPC endpoints."""

    host: str = "127.0.0.1"
    port: int = 8332
    user: str = ""
    password: str = ""
    wallet_name: Optional[str] = None
    timeout: int = 30
    currency_symbol: Optional[str] = None
    capabilities: NodeCapabilities = BITCOIN_CORE


class BitcoinRPC:
    """Thin async client around Bitcoin Core compatible RPC servers."""

    def __init__(self, config: RPCConfig):
        self.config = config
        self._session: Optional[aiohttp.ClientSession] = None
        self._request_id = 0
        if config.wallet_name and not self.capabilities.multiwallet:
            key = (config.currency_symbol, config.wallet_name)
            if key not in _ignored_wallet_names:
                _ignored_wallet_names.add(key)
                logger.warning(
                    "%s: ignoring wallet_name %r because %s has no multiwallet "
                    "support; requests go to the node's only wallet (-wallet= in "
                    "its config). Unset wallet_name for this currency.",
                    self._subject,
                    config.wallet_name,
                    self.capabilities.node,
                )

    @property
    def capabilities(self) -> NodeCapabilities:
        return self.config.capabilities

    @property
    def _subject(self) -> str:
        return self.config.currency_symbol or "wallet"

    @property
    def base_url(self) -> str:
        return f"http://{self.config.host}:{self.config.port}"

    @property
    def wallet_name(self) -> Optional[str]:
        """Wallet that wallet RPCs are scoped to; None means the node default."""
        if self.config.wallet_name and self.capabilities.multiwallet:
            return self.config.wallet_name
        return None

    @property
    def url(self) -> str:
        if self.wallet_name:
            return f"{self.base_url}/wallet/{self.wallet_name}"
        return self.base_url

    async def __aenter__(self) -> "BitcoinRPC":
        auth = aiohttp.BasicAuth(self.config.user, self.config.password)
        timeout = aiohttp.ClientTimeout(total=self.config.timeout)
        self._session = aiohttp.ClientSession(auth=auth, timeout=timeout)
        return self

    async def __aexit__(self, *exc):
        if self._session:
            await self._session.close()
            self._session = None

    async def call(
        self,
        method: str,
        params: Optional[List[Any]] = None,
        *,
        wallet_endpoint: bool = True,
    ) -> Any:
        """Send one JSON-RPC 1.0 request and return its ``result``.

        ``wallet_endpoint=False`` sends node-level methods (``loadwallet`` and
        friends) to the base URL even when the client is scoped to a wallet.

        Raises :class:`WalletError` for an RPC error reply, or for a 4xx reply
        without a JSON-RPC body (the HTTP server refused the request before
        any RPC ran). Raises :class:`WalletRPCUnavailable` when the outcome is
        unknown: a transport failure, or any other reply that is not JSON-RPC.
        """
        if not self._session:
            raise WalletError(ErrorCode.WalletRPCError, "RPC session not initialized")
        self._request_id += 1
        payload = {
            "jsonrpc": "1.0",
            "id": self._request_id,
            "method": method,
            "params": params or [],
        }
        url = self.url if wallet_endpoint else self.base_url
        try:
            async with self._session.post(url, json=payload) as resp:
                status = resp.status
                reason = resp.reason or ""
                body = await resp.read()
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            # Transport failure: the request may or may not have reached the
            # node. For a broadcast this means the tx's fate is UNKNOWN, so
            # raise the distinct WalletRPCUnavailable that callers must not
            # treat as "definitely not sent".
            raise WalletRPCUnavailable(
                ErrorCode.WalletRPCError, f"RPC connection error: {exc}"
            ) from exc
        data = _decode_json(body)
        if isinstance(data, dict):
            if data.get("error"):
                raise _rpc_error(method, data["error"], status)
            if status < 400:
                return data.get("result")
        raise self._http_error(method, url != self.base_url, status, reason, body)

    def _http_error(
        self, method: str, wallet_scoped: bool, status: int, reason: str, body: bytes
    ) -> WalletError:
        text = body.decode("utf-8", errors="replace").strip()
        if text:
            snippet = " ".join(text.split())[:_BODY_SNIPPET_CHARS]
            got = f"a body that is not a JSON-RPC reply: {snippet!r}"
        else:
            got = "an empty body"
        endpoint = "/wallet/<wallet_name>" if wallet_scoped else "/"
        status_text = f"{status} {reason}".strip()
        message = (
            f"RPC call {method} failed: HTTP {status_text} with {got} "
            f"from the node's {endpoint} endpoint"
        )
        hint = _http_hint(status, wallet_scoped)
        if hint:
            message = f"{message}; {hint}"
        # A 4xx without a JSON-RPC body is the HTTP layer refusing the request
        # (credentials, rpcallowip, unknown path) before any RPC ran, so e.g. a
        # sendtoaddress was definitely not broadcast. Any other reply may have
        # come after the RPC ran (a proxy's 502/504, a garbled 200): unknown.
        error_cls = WalletError if 400 <= status < 500 else WalletRPCUnavailable
        return error_cls(ErrorCode.WalletRPCError, message, http_status=status)

    def _unsupported(self, method: str, reason: str) -> WalletError:
        return WalletError(
            ErrorCode.WalletUnsupportedOperation,
            f"{method} is not supported by this {self.capabilities.node} "
            f"node/wallet ({self._subject}): {reason}",
        )

    def _require_multiwallet(self, method: str) -> None:
        if not self.capabilities.multiwallet:
            raise self._unsupported(
                method,
                "the node has no multiwallet support and serves the single "
                "wallet set with -wallet= in its config",
            )

    # ------------------------------------------------------------------
    # Wallet management
    # ------------------------------------------------------------------
    async def get_wallet_info(self) -> Dict[str, Any]:
        info = await self.call("getwalletinfo")
        if isinstance(info, dict) and "balance" not in info:
            # Bitcoin Core dropped the deprecated balance fields from
            # getwalletinfo (absent in 31.1); getbalances has them.
            try:
                balances = await self.call("getbalances")
            except WalletError as exc:
                logger.warning("%s: getbalances failed: %s", self._subject, exc)
            else:
                mine = (balances or {}).get("mine") or {}
                info = {
                    **info,
                    "balance": mine.get("trusted"),
                    "unconfirmed_balance": mine.get("untrusted_pending"),
                    "immature_balance": mine.get("immature"),
                }
        return info

    async def list_wallets(self) -> List[str]:
        self._require_multiwallet("listwallets")
        return await self.call("listwallets", wallet_endpoint=False)

    async def load_wallet(self, wallet_name: str) -> Dict[str, Any]:
        self._require_multiwallet("loadwallet")
        return await self.call("loadwallet", [wallet_name], wallet_endpoint=False)

    async def unload_wallet(self, wallet_name: Optional[str] = None) -> Dict[str, Any]:
        """Unload ``wallet_name``, or else the wallet this client is scoped to.

        Litecoin Core 0.21 rejects a request that names the wallet both in the
        URL and in the params (-8 "Both the RPC endpoint wallet and wallet_name
        parameter were provided"); Bitcoin Core only rejects two *different*
        names. So use the forms every multiwallet node accepts: the name as the
        param on the base URL, or no param on the wallet URL.
        """
        self._require_multiwallet("unloadwallet")
        if wallet_name:
            return await self.call("unloadwallet", [wallet_name], wallet_endpoint=False)
        if self.wallet_name:
            return await self.call("unloadwallet", [])
        raise WalletError(
            ErrorCode.InvalidInput,
            "unloadwallet needs a wallet: no name given and no wallet_name configured",
        )

    async def backup_wallet(self, destination: str) -> Dict[str, Any]:
        """Have the node copy its wallet file to ``destination`` on its host.

        Returns ``{"filename": ...}`` naming the file the node wrote; see
        :meth:`_node_file_path` for nodes that only write under their datadir.
        """
        target, written = await self._node_file_path(destination)
        await self.call("backupwallet", [target])
        return written

    async def dump_wallet(self, filename: str) -> Dict[str, Any]:
        """Dump the wallet's private keys to ``filename`` on the node host."""
        self._require_key_dump("dumpwallet")
        target, written = await self._node_file_path(filename)
        try:
            result = await self.call("dumpwallet", [target])
        except WalletError as exc:
            self._raise_if_key_dump_unsupported("dumpwallet", exc)
            raise
        # Bitcoin and Litecoin Core answer {"filename": <absolute path>};
        # Dogecoin Core 1.14 answers null, which is a success too.
        if isinstance(result, dict) and result.get("filename"):
            return {**written, **result}
        return written

    async def import_wallet(self, filename: str) -> None:
        """Import keys from a dump file; ``filename`` is a path on the node host."""
        self._require_key_dump("importwallet")
        try:
            await self.call("importwallet", [filename])
        except WalletError as exc:
            self._raise_if_key_dump_unsupported("importwallet", exc)
            raise

    def _require_key_dump(self, method: str) -> None:
        if self.capabilities.key_dump is False:
            raise self._unsupported(method, "the node has no key dump/import RPCs")

    def _raise_if_key_dump_unsupported(self, method: str, exc: WalletError) -> None:
        message = str(exc.args[1] if len(exc.args) > 1 else "").lower()
        if exc.rpc_code == RPC_METHOD_NOT_FOUND:
            raise self._unsupported(
                method,
                "this node version does not have it (Bitcoin Core removed "
                "dumpwallet/importwallet together with legacy wallets); back the "
                "wallet up with backupwallet instead",
            ) from exc
        if exc.rpc_code == RPC_WALLET_ERROR and (
            "legacy" in message or "does not support this command" in message
        ):
            raise self._unsupported(
                method,
                "it only works with legacy wallets and this is a descriptor "
                "wallet; back the wallet up with backupwallet instead",
            ) from exc

    async def _node_file_path(self, path: str) -> Tuple[str, Dict[str, Any]]:
        """Return the path argument to send and a ``{"filename": ...}`` result.

        Nodes with ``backups_in_datadir`` (Dogecoin Core 1.14) keep only the
        basename of a backup/dump path, write the file to
        ``<datadir>/[<network>/]backups/<basename>`` and refuse to overwrite an
        existing file. They are sent the basename, so the request says what
        will happen, and the result spells out where the file lands.
        """
        if not self.capabilities.backups_in_datadir:
            return path, {"filename": path}
        basename = re.split(r"[\\/]", path.strip())[-1]
        if basename in ("", ".", ".."):
            raise WalletError(
                ErrorCode.InvalidInput,
                f"{self.capabilities.node} needs a file name for wallet backups "
                f"and dumps, got {path!r}",
            )
        info = await self.call("getblockchaininfo")
        chain = info.get("chain") if isinstance(info, dict) else None
        subdir = _CHAIN_SUBDIRS.get(chain, f"{chain}/" if chain else "")
        return basename, {
            "filename": f"<datadir>/{subdir}backups/{basename}",
            "requested": path,
            "note": (
                f"{self.capabilities.node} ignores the directory part: the file "
                "is written under the node's data directory on the node host, "
                "and an existing file of that name is never overwritten"
            ),
        }

    # ------------------------------------------------------------------
    # Address management
    # ------------------------------------------------------------------
    async def get_new_address(
        self, label: str = "", address_type: Optional[str] = None
    ) -> str:
        params: List[Any] = [label]
        if address_type:
            if address_type.lower() == "mweb":
                # Litecoin MWEB receives show up in listtransactions without a
                # "vout", and deposit tracking is keyed on (txid, vout).
                raise WalletError(
                    ErrorCode.InvalidInput,
                    "MWEB deposit addresses are not supported",
                )
            params.append(address_type)
        return await self.call("getnewaddress", params)

    async def validate_address(self, address: str) -> Dict[str, Any]:
        return await self.call("validateaddress", [address])

    async def list_transactions(
        self,
        label: str = "*",
        count: int = 10,
        skip: int = 0,
        include_watchonly: bool = False,
    ) -> List[Dict[str, Any]]:
        """Recent wallet transactions, newest last.

        Field availability varies: Dogecoin Core 1.14 has no ``blockheight``,
        and a Litecoin receive into an MWEB address has no ``vout``.
        """
        return await self.call(
            "listtransactions", [label, count, skip, include_watchonly]
        )

    async def get_transaction(
        self, txid: str, include_watchonly: bool = False
    ) -> Dict[str, Any]:
        return await self.call("gettransaction", [txid, include_watchonly])

    async def list_unspent(
        self,
        min_conf: int = 1,
        max_conf: int = 9999999,
        addresses: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        return await self.call("listunspent", [min_conf, max_conf, addresses or []])

    # ------------------------------------------------------------------
    # Sending funds
    # ------------------------------------------------------------------
    async def send_to_address(
        self,
        address: str,
        amount: Decimal,
        comment: str = "",
        comment_to: str = "",
        subtract_fee: bool = False,
    ) -> str:
        return await self.call(
            "sendtoaddress",
            [address, float(amount), comment, comment_to, subtract_fee],
        )

    async def send_many(
        self,
        amounts: Dict[str, Decimal],
        min_conf: int = 1,
        comment: str = "",
        subtract_fee_from: Optional[List[str]] = None,
    ) -> str:
        formatted = {addr: float(value) for addr, value in amounts.items()}
        return await self.call(
            "sendmany",
            ["", formatted, min_conf, comment, subtract_fee_from or []],
        )

    # ------------------------------------------------------------------
    # Fee estimation
    # ------------------------------------------------------------------
    async def estimate_smart_fee(
        self,
        conf_target: int = 6,
        estimate_mode: str = "ECONOMICAL",
    ) -> Dict[str, Any]:
        params: List[Any] = [conf_target]
        if self.capabilities.estimatesmartfee_mode:
            params.append(estimate_mode)
        # Without an estimate the reply has no feerate (Bitcoin/Litecoin Core)
        # or feerate -1 (Dogecoin Core); callers fall back to a default rate.
        result = await self.call("estimatesmartfee", params)
        if (
            isinstance(result, dict)
            and "feerate" in result
            and result["feerate"] is not None
        ):
            result["feerate"] = Decimal(str(result["feerate"]))
        return result

    # ------------------------------------------------------------------
    # Blockchain info helpers
    # ------------------------------------------------------------------
    async def get_blockchain_info(self) -> Dict[str, Any]:
        return await self.call("getblockchaininfo")

    async def get_block_count(self) -> int:
        return await self.call("getblockcount")

    async def get_balance(self, min_conf: int = 1) -> Decimal:
        result = await self.call("getbalance", ["*", min_conf])
        return Decimal(str(result))

    async def get_unconfirmed_balance(self) -> Decimal:
        try:
            result = await self.call("getunconfirmedbalance")
        except WalletError as exc:
            if exc.rpc_code != RPC_METHOD_NOT_FOUND:
                raise
            # Bitcoin Core 31.1 no longer has getunconfirmedbalance.
            balances = await self.call("getbalances")
            result = ((balances or {}).get("mine") or {}).get("untrusted_pending", 0)
        return Decimal(str(result))


def _decode_json(body: bytes) -> Any:
    if not body or not body.strip():
        return None
    try:
        return json.loads(body)
    except ValueError:
        return None


def _rpc_error(method: str, error: Any, status: int) -> WalletError:
    rpc_code = None
    if isinstance(error, dict):
        message = error.get("message") or json.dumps(error)
        if isinstance(error.get("code"), int):
            rpc_code = error["code"]
    else:
        message = error
    return WalletError(
        ErrorCode.WalletRPCError,
        f"RPC call {method} failed: {message}",
        rpc_code=rpc_code,
        http_status=status,
    )


def _http_hint(status: int, wallet_scoped: bool) -> str:
    if status == 401:
        return "the node rejected the credentials; check rpc_user/rpc_password"
    if status == 403:
        return "the node refused this client; check its rpcallowip setting"
    if status == 404 and wallet_scoped:
        return (
            "the node has no /wallet/<name> endpoint, i.e. no multiwallet "
            "support (Dogecoin Core 1.14), so leave wallet_name unset for "
            "this currency"
        )
    if status == 404:
        return "check that rpc_host/rpc_port point at the node's RPC port"
    return ""
