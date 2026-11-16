"""Per-coin RPC capabilities of the full nodes the wallet code talks to.

txwtf drives Bitcoin Core, Litecoin Core and Dogecoin Core through one
Bitcoin-style JSON-RPC client (:class:`txwtf.core.wallet.rpc.BitcoinRPC`), but
the three node families do not expose the same RPC surface. Every difference
the client has to work around is described here once, per node family, and
looked up by currency symbol, so the rest of the wallet code never has to
special-case a coin.

The entries were checked against regtest nodes running the official release
binaries: Bitcoin Core 31.1, Litecoin Core 0.21.5.8 and Dogecoin Core 1.14.9.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Dict, Optional


@dataclass(frozen=True)
class NodeCapabilities:
    """What a coin node's RPC interface supports.

    Attributes:
        node: Node family, used in error messages and the admin UI.
        multiwallet: The node serves ``/wallet/<name>`` endpoints and has
            ``loadwallet``/``unloadwallet``/``listwallets``. Without it there
            is exactly one wallet (picked with ``-wallet=<file>`` in the node
            config), every request goes to the base URL, and ``wallet_name``
            is ignored.
        estimatesmartfee_mode: ``estimatesmartfee`` accepts the
            ``estimate_mode`` argument. Without it only ``[conf_target]`` is
            sent; a second argument is a usage error.
        listtransactions_blockheight: ``listtransactions`` entries carry
            ``blockheight``. Consumers must tolerate its absence either way.
        backups_in_datadir: ``backupwallet``/``dumpwallet`` keep only the
            basename of the requested path and write the file to
            ``<datadir>/[<network>/]backups/<basename>`` on the node host,
            refusing to overwrite an existing file.
        key_dump: Whether ``dumpwallet``/``importwallet`` work. ``None``
            means it depends on the node version and the wallet type, and is
            found out by making the call.
        mweb: The chain has MimbleWimble Extension Block (MWEB) outputs.
    """

    node: str
    multiwallet: bool = True
    estimatesmartfee_mode: bool = True
    listtransactions_blockheight: bool = True
    backups_in_datadir: bool = False
    key_dump: Optional[bool] = None
    mweb: bool = False

    def as_dict(self) -> Dict[str, Any]:
        return asdict(self)


BITCOIN_CORE = NodeCapabilities(
    node="Bitcoin Core",
    # dumpwallet/importwallet only ever worked for legacy (BDB) wallets.
    # Descriptor wallets, the default since 23.0, reject them with RPC error
    # -4, and newer releases dropped legacy wallets along with both RPCs
    # (31.1 answers -32601 Method not found).
    key_dump=None,
)

LITECOIN_CORE = NodeCapabilities(
    node="Litecoin Core",
    # 0.21.x creates legacy BDB wallets only (descriptor wallets are disabled
    # upstream), so dumpwallet/importwallet work.
    key_dump=True,
    mweb=True,
)

DOGECOIN_CORE = NodeCapabilities(
    node="Dogecoin Core",
    # 1.14.x is based on Bitcoin Core 0.14: one wallet per node, /wallet/<name>
    # answers HTTP 404 with an empty body, and loadwallet/unloadwallet/
    # listwallets/createwallet/getbalances answer -32601 Method not found.
    multiwallet=False,
    estimatesmartfee_mode=False,
    listtransactions_blockheight=False,
    backups_in_datadir=True,
    key_dump=True,
)

_BY_SYMBOL: Dict[str, NodeCapabilities] = {
    "BTC": BITCOIN_CORE,
    "LTC": LITECOIN_CORE,
    "DOGE": DOGECOIN_CORE,
}


def capabilities_for(currency_symbol: Optional[str]) -> NodeCapabilities:
    """Return the capabilities of the node that serves ``currency_symbol``.

    Unknown symbols get Bitcoin Core semantics, which is what the RPC client
    assumed for every coin before this table existed.
    """

    return _BY_SYMBOL.get((currency_symbol or "").upper(), BITCOIN_CORE)
